// Tool configuration/bridge only: raw-message policy lives in stdlib Python.
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

function allowed(input, ...args) {
  const result = spawnSync(process.env.HEXALITH_GUARD_PYTHON || 'python3',
    ['-I', fileURLToPath(new URL('../lib/commit_policy.py', import.meta.url)), ...args],
    { input, encoding: 'utf8', timeout: 15000, maxBuffer: 1024 * 1024 });
  if (result.status !== 0 || !['true', 'false'].includes(result.stdout.trim())) {
    throw new Error('trusted commit policy failed');
  }
  return result.stdout.trim() === 'true';
}

export function policy(preset, parserPreset) {
  return {
    ...preset,
    parserPreset,
    defaultIgnores: false,
    plugins: [{ rules: {
      'no-skip-ci': (parsed) => [
        allowed(parsed.raw), 'GitHub workflow skip markers and skip-checks trailers are forbidden',
      ],
      'no-planning-id': (parsed) => [
        allowed(parsed.header, '--header'), 'Remove planning identifiers from the scope and subject',
      ],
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
