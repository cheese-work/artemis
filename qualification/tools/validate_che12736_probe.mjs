#!/usr/bin/env node
import { readFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { dirname, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

const NODE_VERSION = 'v22.23.5';
const REQUIRED_SECTIONS = ['gpu', 'pcm', 'fetchDecode', 'audioOverlap', 'heartbeat', 'idbWrite', 'frame'];
const EXPECTED = {
  schema: 'rmxp-device-probe/1',
  provenance: 'measured',
  platform: 'android',
  model: 'SM-A600G',
  chip: 'universal7870',
  ramGB: 3,
  osVersion: 'Android 10',
  browser: 'Chrome',
  physical: true,
  standalonePwa: false,
};

function fail(message) {
  console.error(`FAIL: ${message}`);
  process.exitCode = 1;
}

function parseArgs(argv) {
  const result = { self_test: false };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--self-test') result.self_test = true;
    else if (['--report', '--expected-sha', '--ua-file', '--ceilings'].includes(arg)) {
      const value = argv[++i];
      if (!value) throw new Error(`missing value after ${arg}`);
      result[arg.slice(2).replaceAll('-', '_')] = value;
    } else throw new Error(`unknown argument: ${arg}`);
  }
  return result;
}

function observedChromeVersion(ua) {
  return /Chrome\/([\d.]+)/.exec(ua)?.[1] ?? '';
}

function validateIdentity(report, expectedUa) {
  const errors = [];
  const d = report?.device;
  if (!d || typeof d !== 'object') return ['device object missing'];
  for (const [key, expected] of Object.entries(EXPECTED)) {
    const actual = key === 'schema' ? report.schema : key === 'provenance' ? report.provenance : d[key];
    if (actual !== expected) errors.push(`${key}: expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`);
  }
  if (!expectedUa || d.userAgent !== expectedUa) errors.push('device.userAgent does not match the captured preflight UA');
  const uaVersion = observedChromeVersion(expectedUa);
  if (!uaVersion || !uaVersion.startsWith('143.')) errors.push('captured UA does not identify Chrome major 143');
  if (d.browserVersion !== uaVersion) errors.push(`browserVersion: expected detected UA value ${JSON.stringify(uaVersion)}, got ${JSON.stringify(d.browserVersion)}`);
  for (const key of REQUIRED_SECTIONS) {
    if (!Object.hasOwn(report, key) || report[key] == null) errors.push(`telemetry section missing: ${key}`);
  }
  return errors;
}

function validFixture(ua) {
  return {
    schema: EXPECTED.schema,
    provenance: EXPECTED.provenance,
    device: {
      platform: EXPECTED.platform,
      model: EXPECTED.model,
      chip: EXPECTED.chip,
      ramGB: EXPECTED.ramGB,
      osVersion: EXPECTED.osVersion,
      browser: EXPECTED.browser,
      browserVersion: observedChromeVersion(ua),
      userAgent: ua,
      physical: EXPECTED.physical,
      standalonePwa: EXPECTED.standalonePwa,
    },
    gpu: { steps: [1, 2], limitReason: 'budget-reached', failedAt: null },
    pcm: { steps: [1, 2], limitReason: 'budget-reached', failedAt: null },
    fetchDecode: { steps: [1, 2], limitReason: 'budget-reached', failedAt: null },
    audioOverlap: { steps: [1, 2], limitReason: 'budget-reached', failedAt: null, bufferBytes: 1 },
    heartbeat: { intervalMs: 250, gapsMs: [0, 1, 2, 3, 4] },
    idbWrite: { writeMs: [1, 2, 3, 4, 5] },
    frame: { frameTimesMs: Array(300).fill(16) },
  };
}

async function loadOracle(ceilingsPath) {
  if (!ceilingsPath) throw new Error('--ceilings is required');
  const path = resolve(ceilingsPath);
  const moduleUrl = pathToFileURL(path).href;
  const { validateReport } = await import(moduleUrl);
  if (typeof validateReport !== 'function') throw new Error('pinned ceilings.js has no validateReport export');
  return { validateReport, moduleDir: dirname(path) };
}

async function selfTest(ceilingsPath) {
  const { validateReport, moduleDir } = await loadOracle(ceilingsPath);
  const ua = 'Mozilla/5.0 (Linux; Android 10; SM-A600G) AppleWebKit/537.36 Chrome/143.0.0.0 Mobile Safari/537.36';
  const valid = validFixture(ua);
  const validErrors = validateReport(valid);
  const validIdentityErrors = validateIdentity(valid, ua);
  if (validErrors.length || validIdentityErrors.length) {
    fail(`valid fixture rejected: ${JSON.stringify([...validErrors, ...validIdentityErrors])}`);
    return;
  }
  console.log('PASS: valid fixture accepted by archive validateReport and identity checks');

  const rejected = structuredClone(valid);
  delete rejected.idbWrite;
  const rejectedErrors = validateReport(rejected);
  const rejectedIdentityErrors = validateIdentity(rejected, ua);
  if (!rejectedErrors.some((e) => e.code === 'idb-samples-insufficient') || !rejectedIdentityErrors.some((e) => e.includes('idbWrite'))) {
    fail(`rejected fixture was not rejected for missing IndexedDB telemetry: ${JSON.stringify([...rejectedErrors, ...rejectedIdentityErrors])}`);
    return;
  }
  console.log('PASS: rejected fixture refused for missing IndexedDB telemetry');
  console.log(`Oracle: ${resolve(moduleDir, 'ceilings.js')}`);
}

async function validateReportFile(args) {
  for (const key of ['report', 'expected_sha', 'ua_file', 'ceilings']) {
    if (!args[key]) throw new Error(`--${key.replaceAll('_', '-')} is required`);
  }
  const { validateReport } = await loadOracle(args.ceilings);
  const raw = await readFile(args.report);
  const expectedSha = args.expected_sha.trim().toLowerCase();
  if (!/^[a-f0-9]{64}$/.test(expectedSha)) throw new Error('expected #sha must be 64 lowercase hex characters');
  const actualSha = createHash('sha256').update(raw).digest('hex');
  if (actualSha !== expectedSha) throw new Error(`#sha mismatch: expected ${expectedSha}, downloaded bytes ${actualSha}`);
  const report = JSON.parse(raw.toString('utf8'));
  const ua = (await readFile(args.ua_file, 'utf8')).replace(/\r?\n$/, '');
  const oracleErrors = validateReport(report);
  const identityErrors = validateIdentity(report, ua);
  if (oracleErrors.length || identityErrors.length) {
    throw new Error(`report rejected: ${JSON.stringify({ oracle: oracleErrors, identity: identityErrors })}`);
  }
  console.log(`PASS: SHA-256 ${actualSha}; validateReport returned 0 errors; identity and all seven telemetry sections match`);
}

try {
  if (process.version !== NODE_VERSION) throw new Error(`Node ${NODE_VERSION} required; found ${process.version}`);
  const args = parseArgs(process.argv.slice(2));
  if (args.self_test) await selfTest(args.ceilings);
  else await validateReportFile(args);
} catch (error) {
  fail(error instanceof Error ? error.message : String(error));
}
