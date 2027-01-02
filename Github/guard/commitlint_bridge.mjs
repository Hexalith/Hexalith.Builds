// Tool configuration/bridge only: raw-message policy lives in stdlib Python.
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

let precomputedPolicy = null;

export function setPrecomputedPolicy(map) {
  precomputedPolicy = map;
}

function allowed(input, ...args) {
  const result = spawnSync(process.env.HEXALITH_GUARD_PYTHON || 'python3',
    ['-I', fileURLToPath(new URL('../lib/commit_policy.py', import.meta.url)), ...args],
    { input, encoding: 'utf8', timeout: 15000, maxBuffer: 1024 * 1024 });
  if (result.status !== 0 || !['true', 'false'].includes(result.stdout.trim())) {
    throw new Error('trusted commit policy failed');
  }
  return result.stdout.trim() === 'true';
}

function lookupPrecomputed(parsed, field) {
  if (!precomputedPolicy) return undefined;
  const key = JSON.stringify([parsed.raw ?? '', parsed.header ?? '']);
  const entry = precomputedPolicy.get(key);
  return entry ? entry[field] : undefined;
}

export function policy(preset, parserPreset) {
  return {
    ...preset,
    parserPreset,
    defaultIgnores: false,
    plugins: [{ rules: {
      'no-skip-ci': (parsed) => {
        const cached = lookupPrecomputed(parsed, 'raw');
        return [
          cached !== undefined ? cached : allowed(parsed.raw),
          'GitHub workflow skip markers and skip-checks trailers are forbidden',
        ];
      },
      'no-planning-id': (parsed) => {
        const cached = lookupPrecomputed(parsed, 'header');
        return [
          cached !== undefined ? cached : allowed(parsed.header, '--header'),
          'Remove planning identifiers from the scope and subject',
        ];
      },
    } }],
    rules: {
      ...preset.rules,
      'body-max-line-length': [2, 'always', 200],
      'header-max-length': [2, 'always', 200],
      'type-enum': [2, 'always', ['build', 'ci', 'docs', 'feat', 'fix', 'perf', 'refactor', 'revert', 'style', 'test']],
      'no-skip-ci': [2, 'always'],
      'no-planning-id': [2, 'always'],
    },
  };
}
