"""Committed action policy fixtures using the actual pinned js-yaml CLI."""

from __future__ import annotations

import atexit
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import expected_state as state
import guard_actions
from test_expected_state import Repository


ROOT = Path(__file__).resolve().parents[3]
PIN = "a" * 40
VALID = "name: Fixture\ndescription: Exercise a custom action\nruns:\n  using: composite\n  steps:\n    - shell: bash\n      run: echo passed\n"

_JS_YAML_WORKER_SCRIPT = r"""
import { createInterface } from 'node:readline';
import { pathToFileURL } from 'node:url';

const { loadAll } = await import(pathToFileURL(process.argv[1]).href);
const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
for await (const line of rl) {
  if (!line) continue;
  const text = JSON.parse(line);
  try {
    const output = [];
    loadAll('# YAML data\n' + text, (doc) => { output.push(doc); }, {});
    const value = output.length === 0 ? null : output.length === 1 ? output[0] : output;
    process.stdout.write(JSON.stringify({ ok: true, value }) + '\n');
  } catch {
    process.stdout.write(JSON.stringify({ ok: false }) + '\n');
  }
}
"""


class _JsYamlWorker:
    """Persistent Node process bound to the root-verified pinned js-yaml module."""

    def __init__(self):
        self.cli = ROOT / "node_modules/js-yaml/bin/js-yaml.mjs"
        self.module = ROOT / "node_modules/js-yaml/dist/js-yaml.mjs"
        expected = json.loads((ROOT / "package.json").read_text())["devDependencies"]["js-yaml"]
        package = json.loads((self.cli.parents[1] / "package.json").read_text())
        if package["version"] != expected:
            raise AssertionError(f"action tests require the committed js-yaml {expected} pin")
        self.process = subprocess.Popen(
            ["node", "--input-type=module", "-e", _JS_YAML_WORKER_SCRIPT, str(self.module)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        atexit.register(self.close)

    def parse(self, text):
        if self.process.poll() is not None:
            raise state.ExpectedStateError("pinned YAML parser exited unexpectedly")
        self.process.stdin.write(json.dumps(text) + "\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if not line:
            raise state.ExpectedStateError("pinned YAML parser did not return a single JSON value")
        payload = json.loads(line)
        if not payload.get("ok"):
            raise state.ExpectedStateError("pinned YAML parser rejected input")
        return payload["value"]

    def close(self):
        if self.process.poll() is None:
            try:
                self.process.stdin.close()
                self.process.wait(timeout=5)
            except Exception:
                self.process.kill()
                self.process.wait()


_SHARED_JS_YAML_WORKER: _JsYamlWorker | None = None


class PinnedParser:
    """A test adapter to root's already signature-verified, integrity lock pin."""

    def __init__(self):
        global _SHARED_JS_YAML_WORKER
        if _SHARED_JS_YAML_WORKER is None or _SHARED_JS_YAML_WORKER.process.poll() is not None:
            _SHARED_JS_YAML_WORKER = _JsYamlWorker()
        self.worker = _SHARED_JS_YAML_WORKER
        self.calls = 0

    def parse_yaml(self, text):
        self.calls += 1
        return self.worker.parse(text)


class ActionLintTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repository = Repository(Path(temporary.name) / "module")
        self.parser = PinnedParser()

    def write(self, data=VALID, name="fixture", extension="yml"):
        path = ".github/actions/" + name + "/action." + extension
        self.repository.write(path, data)
        return path

    def lint(self):
        self.repository.commit()
        guard_actions.lint(state.tree_snapshot(state.Git(self.repository.root)), self.parser)

    def reject(self, data, rule, *, name="fixture"):
        path = self.write(data, name)
        with self.assertRaises(state.ExpectedStateError) as raised:
            self.lint()
        self.assertIn(state.escaped(path), str(raised.exception))
        self.assertIn(rule, str(raised.exception))
        self.assertIn(state.OWNERSHIP_MESSAGE, str(raised.exception))

    def test_dormant_nested_metadata_both_extensions_and_json_style_are_parsed(self):
        self.write(name="dormant/nested")
        self.write(json.dumps({"runs": {"using": "composite", "steps": [{"shell": "bash", "run": "echo okay"}]}}),
                   name="other", extension="yaml")
        self.repository.write("other/action.yml", "unrelated invalid YAML")
        self.lint()
        self.assertEqual(2, self.parser.calls)

    def test_flow_aliases_quoting_and_literal_uses_inside_a_run_block(self):
        self.write("name: Quoted\ndescription: Flow and aliases\n"
                   "reference: &target third/party/path@" + PIN + "\n"
                   "runs: {using: composite, steps: [{uses: *target, with: {option: value}}, {shell: bash, env: {MODE: test}, run: 'dotnet test \"some project.csproj\" --no-build'}]}\n")
        self.write("runs:\n  using: composite\n  steps:\n    - shell: bash\n      run: |\n        echo 'uses: unpinned/action@main'\n", name="literal")
        self.lint()

    def test_existing_sample_actions_pass_with_their_explicit_project_commands(self):
        for name in ("after-unit-tests", "sample-windows"):
            self.write((ROOT / ".github/actions" / name / "action.yml").read_text(), name=name)
        self.lint()

    def test_unsafe_yaml_and_invalid_structures_fail_with_logical_paths(self):
        cases = [
            ("[]", "single mapping"),
            ("runs: {using: node24, main: index.js}", "composite"),
            ("runs: {using: docker, image: Dockerfile}", "composite"),
            ("runs: {using: composite, steps: []}", "nonempty sequence"),
            ("runs: {using: composite, steps: [text]}", "must be a mapping"),
            ("runs: {using: composite, steps: [{run: echo okay}]}", "requires a shell"),
            ("runs: {using: composite, steps: [{shell: bash, run: 123}]}", "nonempty text"),
            ("runs: {using: composite, steps: [{shell: bash, run: echo, uses: other/action@main}]}", "exactly one"),
            ("runs: {using: composite, steps: [{name: missing-command}]}", "exactly one"),
            ("runs: {using: composite, steps: [{shell: bash, run: echo, env: not-a-mapping}]}", "env must be a mapping"),
            ("runs: {using: composite, steps: [{uses: 'third/party@" + PIN + "', with: []}]}", "with must be a mapping"),
            ("runs: {using: composite, using: node24}", "parser"),
            ("!!js/function 'function () {}'", "parser"),
            (VALID + "---\n" + VALID, "parser"),
            ("runs: [", "parser"),
        ]
        for number, (data, rule) in enumerate(cases):
            with self.subTest(rule=rule, number=number):
                self.reject(data, rule, name="invalid-" + str(number))

    def test_invalid_encoding_fails_before_the_parser(self):
        self.write(b"\xff")
        with self.assertRaisesRegex(state.ExpectedStateError, "valid UTF-8"):
            self.lint()
        self.assertEqual(0, self.parser.calls)

    def test_whole_map_expressions_are_accepted_without_evaluation(self):
        expressions = ["${{ inputs.environment }}", "${{ fromJSON('{\"FOO\":\"bar\"}') }}",
                       "${{ fromJSON('{\"FOO\":{\"BAR\":\"it''s literal\"}}') }}"]
        for expression in expressions:
            with self.subTest(expression=expression):
                self.write(json.dumps({"runs": {"using": "composite", "steps": [
                    {"shell": "bash", "run": "echo safe", "env": expression},
                    {"uses": "third/party@" + PIN, "with": expression}]}}), name="expression")
                self.lint()
        for value in ("${{ }}", "prefix ${{ inputs.environment }}", "${{ inputs.environment }} suffix",
                      "${{ inputs.first }} ${{ inputs.second }}"):
            with self.subTest(literal=value):
                self.reject(json.dumps({"runs": {"using": "composite", "steps": [
                    {"shell": "bash", "run": "echo safe", "env": value}]}}), "env must be a mapping", name="expression")

    def test_remote_reference_policy_validates_actual_resolved_uses(self):
        invalid = ["third/party@main", "third/party@v1", "third/party@" + "a" * 39,
                   "../party@" + PIN, "third/..@" + PIN,
                   "third/party/path/../target@" + PIN, "docker://alpine:3", "${{ inputs.action }}",
                   "Hexalith/Hexalith.Builds/Github/prepare@" + PIN, "hexalith/hexalith.builds@v1.2.3"]
        for number, value in enumerate(invalid):
            with self.subTest(value=value):
                self.reject(json.dumps({"runs": {"using": "composite", "steps": [{"uses": value}]}}),
                            "action-structure", name="remote-" + str(number))

    def test_local_targets_require_normalized_committed_regular_metadata(self):
        self.write(name="shared/nested", extension="yaml")
        self.write("runs: {using: composite, steps: [{uses: './.github/actions/shared/nested'}]}\n")
        self.lint()
        for number, value in enumerate(["./Github/prepare", "../.github/actions/shared/nested", ".github/actions/shared/nested",
                                        "./.github/actions/shared/../nested", "./.github/actions/shared//nested",
                                        "./.github/actions/shared/nested/", "./.github/actions/missing"]):
            with self.subTest(value=value):
                self.reject(json.dumps({"runs": {"using": "composite", "steps": [{"uses": value}]}}),
                            "action-structure", name="local-" + str(number))

    def test_symlink_or_gitlink_metadata_are_not_followed(self):
        target = self.repository.root.parent / "private.yml"
        target.write_text(VALID)
        path = self.write()
        metadata = self.repository.root / path
        metadata.unlink()
        metadata.symlink_to(target)
        with self.assertRaisesRegex(state.ExpectedStateError, "regular committed"):
            self.lint()
        metadata.unlink()
        self.repository.command("add", "--all")
        sha = self.repository.command("rev-parse", "HEAD")
        self.repository.command("update-index", "--add", "--cacheinfo", "160000", sha, path)
        self.repository.command("commit", "-qm", "test: metadata gitlink")
        with self.assertRaisesRegex(state.ExpectedStateError, "regular committed"):
            guard_actions.lint(state.tree_snapshot(state.Git(self.repository.root)), self.parser)
        self.assertEqual(0, self.parser.calls)

    def test_deny_list_recognizes_literal_primitives_case_insensitively(self):
        commands = ["DAPR init", "dotnet nuget push package.nupkg", "nuget push package.nupkg",
                    "nuget.exe push package.nupkg", "dapr.exe init",
                    "Docker login registry.example", "podman login registry.example", "helm registry login registry.example",
                    "oras login registry.example", "crane auth login registry.example", "skopeo login registry.example",
                    "az acr login --name example", "npx semantic-release", "semantic-release"]
        for number, command in enumerate(commands):
            with self.subTest(command=command):
                self.reject(json.dumps({"runs": {"using": "composite", "steps": [{"shell": "bash", "run": command}]}}),
                            "deny-list", name="deny-" + str(number))
        for number, action in enumerate(["actions/checkout", "Actions/Setup-Dotnet", "actions/cache",
                                         "docker/login-action", "azure/docker-login", "aws-actions/amazon-ecr-login"]):
            with self.subTest(action=action):
                self.reject(json.dumps({"runs": {"using": "composite", "steps": [{"uses": action + "@" + PIN}]}}),
                            "deny-list", name="deny-action-" + str(number))

    def test_deny_primitives_allow_ordinary_token_quotation_without_evading_policy(self):
        primitives = [("dapr", "init"), ("nuget", "push"), ("docker", "login"),
                      ("podman", "login"), ("helm", "registry", "login"), ("crane", "auth", "login"),
                      ("oras", "login"), ("skopeo", "login"), ("az", "acr", "login")]
        for quote in ('"', "'"):
            for primitive in primitives:
                # Cover quoting only the verb and quoting every command token.
                for tokens in ([*primitive[:-1], quote + primitive[-1] + quote],
                               [quote + token + quote for token in primitive]):
                    command = " ".join(tokens)
                    with self.subTest(command=command):
                        self.reject(json.dumps({"runs": {"using": "composite", "steps": [
                            {"shell": "bash", "run": command}]}}), "deny-list", name="quoted-primitive")

    def test_primitive_executable_paths_are_matched_by_their_literal_basename(self):
        forbidden = ['"/usr/bin/docker" login registry.example', '/usr/bin/docker login registry.example',
                     '"/usr/local/bin/dapr" init', '/usr/local/bin/dapr init',
                     r"& 'C:\Program Files\Docker\docker.exe' 'login' registry.example",
                     r"C:\tools\dapr.exe init", '"/opt/bin/nuget.exe" "push" package.nupkg',
                     '"/usr/bin/helm" registry login registry.example',
                     r"& 'C:\Program Files\Crane\crane.exe' auth login registry.example"]
        for command in forbidden:
            with self.subTest(forbidden=command):
                self.reject(json.dumps({"runs": {"using": "composite", "steps": [
                    {"shell": "bash", "run": command}]}}), "deny-list", name="path-primitive")
        self.write(name="path-primitive")
        allowed = ['"/usr/bin/docker" inspect image', '"/usr/local/bin/dapr" run --app-id example',
                   '/usr/bin/nuget list', '/usr/bin/dockerd login registry.example',
                   r"& 'C:\Program Files\Docker\docker-helper.exe' 'login' registry.example"]
        for command in allowed:
            with self.subTest(allowed=command):
                self.write(json.dumps({"runs": {"using": "composite", "steps": [
                    {"shell": "bash", "run": command}]}}), name="allowed-path")
                self.lint()

    def test_primitive_global_options_do_not_hide_literal_verbs(self):
        for command in ['docker --debug login registry.example',
                        'docker --config "$HOME/.docker" login registry.example',
                        'docker --debug --config settings login registry.example',
                        'helm --debug registry login registry.example',
                        'helm registry --debug login registry.example',
                        'docker --config="/tmp/config" login registry.example',
                        "docker --config='/tmp/config' login registry.example",
                        'helm --registry-config="/tmp/config" registry login registry.example',
                        'nuget -ConfigFile="/tmp/NuGet.Config" push package.nupkg',
                        '"/usr/bin/docker" --context local "login" registry.example',
                        'crane --verbose auth login registry.example']:
            with self.subTest(command=command):
                self.reject(json.dumps({"runs": {"using": "composite", "steps": [
                    {"shell": "bash", "run": command}]}}),
                    "nuget push" if command.startswith("nuget") else "registry login", name="global-options")
        self.write(name="global-options")
        for command in ['docker --config settings inspect image', 'helm --debug registry logout registry.example',
                        'docker ' + '--debug ' * 200 + 'inspect image']:
            with self.subTest(command=command):
                self.write(json.dumps({"runs": {"using": "composite", "steps": [
                    {"shell": "bash", "run": command}]}}), name="allowed-global-options")
                self.lint()

    def test_collection_valued_step_fields_and_remote_control_characters_fail(self):
        for field in ("env", "with"):
            for value in ({"nested": "mapping"}, ["nested-sequence"]):
                with self.subTest(field=field, value=value):
                    self.reject(json.dumps({"runs": {"using": "composite", "steps": [
                        {"run": "echo ok", "shell": "bash", field: {"key": value}}]}}),
                        "scalar values", name="nested-field")
        self.write(name="nested-field")
        for char in ("\x00", "\x1b", "\x7f"):
            with self.subTest(char=repr(char)):
                self.reject(json.dumps({"runs": {"using": "composite", "steps": [
                    {"uses": "third/party/sub" + char + "dir@" + PIN}]}}),
                    "step uses must be a literal", name="remote-controls")

    def test_solution_wide_commands_reject_absent_directory_and_solution_targets(self):
        commands = ["dotnet test", "dotnet build --configuration Release", "dotnet test ./tests", "dotnet test Foo.slnx",
                    "dotnet build Foo.sln", "dotnet test --logger impostor.csproj", "dotnet test --project .",
                    "dotnet test directory project.csproj", "dotnet test --project project.csproj directory",
                    "& dotnet test", 'dotnet "test"', '& "dotnet" "test"', "dotnet.exe test", "dotnet test -- --project Fake.csproj",
                    '"/usr/bin/dotnet" test', "/usr/bin/dotnet build", r'"C:\Program Files\dotnet\dotnet.exe" test',
                    r"C:\tools\dotnet.exe build", "dotnet test > Fake.csproj"]
        commands.append('dotnet --roll-forward="Major" test')
        for number, command in enumerate(commands):
            with self.subTest(command=command):
                self.reject(json.dumps({"runs": {"using": "composite", "steps": [{"shell": "bash", "run": command}]}}),
                            "solution-wide", name="solution-" + str(number))

    def test_every_literal_invocation_on_a_line_is_checked_after_separators_and_redirection(self):
        for separator in (";", "&&", "||"):
            for first in ("dotnet test Good.csproj", "dotnet test Good.csproj 2>&1", "dotnet test Good.csproj > results.log"):
                command = first + " " + separator + " dotnet build"
                with self.subTest(command=command):
                    self.reject(json.dumps({"runs": {"using": "composite", "steps": [
                        {"shell": "bash", "run": command}]}}), "solution-wide", name="later-command")

    def test_explicit_project_positional_switch_quotes_and_continuations_pass(self):
        commands = ['dotnet test "test/My Project.csproj" --no-build --logger trx',
                    "dotnet build src/My.csproj --configuration Release", "dotnet test --project test/Tests.csproj --no-restore",
                    "dotnet test --project=test/Tests.csproj --no-build", "dotnet test --configuration Release test/Tests.csproj",
                    "dotnet test \\\n  --project test/Tests.csproj --no-build", "dotnet test `\n  --project test/Tests.csproj --no-build",
                    '& dotnet "test" --project test/Tests.csproj', '& "dotnet" "test" test/Tests.csproj',
                    "dotnet.exe test test/Tests.csproj", '"/usr/bin/dotnet" test Tests.csproj',
                    r'"C:\Program Files\dotnet\dotnet.exe" test "test\My Project.csproj"',
                    "dotnet test Tests.csproj > results.log", "dotnet test Tests.csproj 2>&1",
                    "dotnet test Tests.csproj 2>> errors.log", "dotnet test Tests.csproj &> results.log",
                    "dotnet test Tests.csproj > results.log && dotnet build Other.csproj",
                    "dotnet test Tests.csproj 2>&1; dotnet test Other.csproj || dotnet test Last.csproj",
                    "dotnet build Foo.csproj /t:Build", "dotnet build /target:Build Foo.csproj",
                    "dotnet test Foo.csproj --blame-hang-dump-type full",
                    "dotnet test --blame-crash-dump-type mini Foo.csproj",
                    "dotnet test --blame-crash-collect-always Foo.csproj"]
        for number, command in enumerate(commands):
            self.write(json.dumps({"runs": {"using": "composite", "steps": [{"shell": "bash", "run": command}]}}),
                       name="explicit-" + str(number))
        self.lint()

    def test_metadata_comments_are_covered_by_the_solution_command_deny_scan(self):
        self.reject(VALID + "# dotnet build --configuration Release\n", "solution-wide", name="comment")

    def test_committed_snapshot_survives_staging_missing_worktree_and_sparse_checkout(self):
        path = self.write()
        self.repository.commit()
        snapshot = state.tree_snapshot(state.Git(self.repository.root))
        self.repository.write(path, "invalid dirty YAML")
        self.repository.command("add", "--all")
        (self.repository.root / path).unlink()
        index = (self.repository.root / ".git/index").read_bytes()
        guard_actions.lint(snapshot, self.parser)
        self.assertEqual(index, (self.repository.root / ".git/index").read_bytes())
        self.assertFalse((self.repository.root / path).exists())
        self.repository.command("read-tree", "HEAD")
        self.repository.command("sparse-checkout", "init", "--cone")
        self.repository.command("sparse-checkout", "set", "outside")
        guard_actions.lint(state.tree_snapshot(state.Git(self.repository.root)), self.parser)

    def test_malicious_path_controls_are_escaped_deterministically(self):
        self.write("runs: {using: node24}", name="bad\n::error::message\x1b[31m")
        self.repository.commit()
        snapshot = state.tree_snapshot(state.Git(self.repository.root))
        errors = []
        for _ in range(2):
            with self.assertRaises(state.ExpectedStateError) as raised:
                guard_actions.lint(snapshot, self.parser)
            errors.append(str(raised.exception))
        self.assertEqual(errors[0], errors[1])
        self.assertIn("bad\\u000a::error::message\\u001b[31m", errors[0])
        self.assertNotIn("\x1b", errors[0])


if __name__ == "__main__":
    unittest.main()
