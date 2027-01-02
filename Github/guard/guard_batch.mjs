// Batch runner for trusted guard commitlint and YAML parsing in one Node process.
import { spawnSync } from 'node:child_process';
import { createRequire } from 'node:module';
import { join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { setPrecomputedPolicy } from './commitlint_bridge.mjs';

const toolsDir = process.env.HEXALITH_GUARD_TOOLS;
if (!toolsDir) throw new Error('trusted guard tool directory is required');

const require = createRequire(join(toolsDir, 'package.json'));

async function readStdin() {
  let result = '';
  process.stdin.setEncoding('utf8');
  for await (const chunk of process.stdin) {
    result += chunk;
  }
  return result;
}

async function importFromTools(specifier) {
  return import(pathToFileURL(require.resolve(specifier)).href);
}

function selectParserOpts(parserPreset) {
  if (typeof parserPreset !== 'object' || parserPreset === null) return undefined;
  if (typeof parserPreset.parserOpts === 'object' && parserPreset.parserOpts !== null) {
    return parserPreset.parserOpts;
  }
  return undefined;
}

function computePolicyBatch(pairs) {
  if (pairs.length === 0) return new Map();
  const result = spawnSync(
    process.env.HEXALITH_GUARD_PYTHON || 'python3',
    ['-I', fileURLToPath(new URL('../lib/commit_policy.py', import.meta.url)), '--batch'],
    { input: JSON.stringify(pairs), encoding: 'utf8', timeout: 15000, maxBuffer: 16 * 1024 * 1024 },
  );
  if (result.status !== 0) {
    throw new Error('trusted commit policy batch failed');
  }
  const evaluated = JSON.parse(result.stdout);
  if (!Array.isArray(evaluated) || evaluated.length !== pairs.length) {
    throw new Error('trusted commit policy batch returned unexpected payload');
  }
  const map = new Map();
  for (let i = 0; i < pairs.length; i += 1) {
    const [rawOk, headerOk] = evaluated[i];
    if (typeof rawOk !== 'boolean' || typeof headerOk !== 'boolean') {
      throw new Error('trusted commit policy batch returned non-boolean entry');
    }
    map.set(JSON.stringify([pairs[i].raw, pairs[i].header]), { raw: rawOk, header: headerOk });
  }
  return map;
}

async function lintMessages(payload) {
  const items = payload.items;
  if (!Array.isArray(items)) throw new Error('items must be an array');
  const [{ default: load }, { default: lint }, { default: parse }] = await Promise.all([
    importFromTools('@commitlint/load'),
    importFromTools('@commitlint/lint'),
    importFromTools('@commitlint/parse'),
  ]);
  const configPath = fileURLToPath(new URL('./commitlint.config.mjs', import.meta.url));
  const loaded = await load({}, { file: configPath, cwd: toolsDir });
  const parserOpts = selectParserOpts(loaded.parserPreset) || {};
  const opts = {
    parserOpts,
    plugins: loaded.plugins || {},
    ignores: loaded.ignores || [],
    defaultIgnores: loaded.defaultIgnores !== false,
  };

  const pairs = [];
  for (const item of items) {
    if (typeof item.message === 'string' && item.message.trim() !== '') {
      const parsed = await parse(item.message, undefined, parserOpts);
      pairs.push({ raw: parsed.raw ?? '', header: parsed.header ?? '' });
    }
  }
  setPrecomputedPolicy(computePolicyBatch(pairs));
  try {
    const outcomes = [];
    for (const item of items) {
      if (typeof item.message !== 'string' || item.message.trim() === '') {
        outcomes.push({ identity: item.identity, valid: false, rules: [] });
        continue;
      }
      const report = await lint(item.message, loaded.rules, opts);
      const rules = [...new Set(report.errors.map((error) => error.name).filter(Boolean))].sort();
      outcomes.push({ identity: item.identity, valid: report.valid, rules });
    }
    process.stdout.write(JSON.stringify({ outcomes }));
  } finally {
    setPrecomputedPolicy(null);
  }
}

function exceedsPrettyLimit(value, maxBytes, depth = 0, state = { bytes: 0 }) {
  if (state.bytes > maxBytes) return true;
  if (value === null || typeof value !== 'object') {
    state.bytes += Buffer.byteLength(JSON.stringify(value) ?? 'null', 'utf8');
    return state.bytes > maxBytes;
  }
  if (Array.isArray(value)) {
    state.bytes += 2;
    for (let i = 0; i < value.length; i += 1) {
      state.bytes += 2 * (depth + 1) + 2;
      if (exceedsPrettyLimit(value[i], maxBytes, depth + 1, state)) return true;
    }
    return state.bytes > maxBytes;
  }
  const keys = Object.keys(value);
  state.bytes += 2;
  for (let i = 0; i < keys.length; i += 1) {
    state.bytes += 2 * (depth + 1) + Buffer.byteLength(keys[i], 'utf8') + 6;
    if (exceedsPrettyLimit(value[keys[i]], maxBytes, depth + 1, state)) return true;
  }
  return state.bytes > maxBytes;
}

async function parseYamlBatch(payload) {
  const documents = payload.documents;
  const maxOutputBytes = payload.maxOutputBytes;
  if (!Array.isArray(documents) || typeof maxOutputBytes !== 'number' || maxOutputBytes <= 0) {
    throw new Error('invalid parse-yaml payload');
  }
  const yaml = require('js-yaml');
  const results = [];
  for (const text of documents) {
    try {
      const document = yaml.load('# guard YAML input\n' + text);
      if (document === null || typeof document !== 'object' || Array.isArray(document)) {
        results.push({ ok: false, reason: 'not_mapping' });
        continue;
      }
      if (exceedsPrettyLimit(document, maxOutputBytes)) {
        results.push({ ok: false, reason: 'output_limit' });
        continue;
      }
      const serialized = JSON.stringify(document, null, '  ');
      if (serialized === undefined || Buffer.byteLength(serialized, 'utf8') + 1 > maxOutputBytes) {
        results.push({ ok: false, reason: 'output_limit' });
        continue;
      }
      results.push({ ok: true, document });
    } catch {
      results.push({ ok: false, reason: 'parse_error' });
    }
  }
  process.stdout.write(JSON.stringify({ results }));
}

const raw = await readStdin();
const payload = JSON.parse(raw);
if (payload.mode === 'lint-messages') {
  await lintMessages(payload);
} else if (payload.mode === 'parse-yaml') {
  await parseYamlBatch(payload);
} else {
  throw new Error('unknown guard batch mode');
}
