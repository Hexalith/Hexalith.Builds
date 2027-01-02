"""Real pinned parser/commitlint policy plus isolated failure/injection controls."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import expected_state as state
import guard_tools
import guard
from test_expected_state import Repository, configuration, BUILDS


class ToolControlsTests(unittest.TestCase):
    def test_manifest_preparation_failure_does_not_expose_private_paths(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(guard_tools.shutil, "copyfile",
                side_effect=OSError("/private/path\x1b secret")):
            with self.assertRaisesRegex(state.ExpectedStateError, "tool preparation failed") as raised:
                guard_tools.Tools(directory)
            self.assertNotIn("secret", str(raised.exception))
            self.assertNotIn(directory, str(raised.exception))

    def test_environment_excludes_module_node_npm_git_and_arbitrary_tokens(self):
        poison = {"NODE_OPTIONS": "--require=/module/evil.js", "NODE_PATH": "/module", "NPM_CONFIG_REGISTRY": "evil",
                  "GIT_CONFIG_COUNT": "2", "GITHUB_TOKEN": "secret", "UNUSUAL_TOKEN": "secret", "COREPACK_HOME": "/module"}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, poison):
            environment = guard_tools.tool_environment(Path(directory))
            for key in poison:
                if key == "NPM_CONFIG_REGISTRY":
                    self.assertEqual("https://registry.npmjs.org/", environment[key])
                else:
                    self.assertNotIn(key, environment)
            self.assertEqual("", Path(environment["NPM_CONFIG_USERCONFIG"]).read_text())

    def test_install_uses_only_trusted_manifest_and_signatures_fail_closed(self):
        calls = []
        def run(arguments, **kwargs):
            calls.append((arguments, kwargs))
            return subprocess.CompletedProcess(arguments, int(arguments[1] == "audit"), "", "\x1b[31mprivate secret")
        with tempfile.TemporaryDirectory() as directory, patch.object(guard_tools.subprocess, "run", side_effect=run):
            with self.assertRaisesRegex(state.ExpectedStateError, "signature verification") as raised:
                guard_tools.Tools(directory)
            self.assertNotIn("private secret", str(raised.exception))
            self.assertEqual([["npm", "ci", "--ignore-scripts"], ["npm", "audit", "signatures"]], [c[0] for c in calls])
            self.assertEqual((guard_tools.SOURCE / "package-lock.json").read_bytes(), (Path(directory) / "package-lock.json").read_bytes())
            self.assertTrue(all(c[1]["cwd"] == Path(directory) and c[1]["timeout"] for c in calls))

    def test_tool_timeouts_and_malicious_output_are_safely_bounded(self):
        tool = object.__new__(guard_tools.Tools)
        with tempfile.TemporaryDirectory() as directory:
            tool.directory, tool.environment = Path(directory), {}
            with patch.object(guard_tools.subprocess, "run", side_effect=subprocess.TimeoutExpired("node", 1)):
                with self.assertRaisesRegex(state.ExpectedStateError, "trusted guard tool failed"):
                    tool.parse_yaml("runs: {}")
            with patch.object(guard_tools.subprocess, "run", return_value=subprocess.CompletedProcess([], 1,
                    "\x1b[31m::error::evil [no-skip-ci]", "/private/path secret")):
                with self.assertRaises(state.ExpectedStateError) as raised:
                    tool.lint_message("fix: unsafe\n", "commit \x1b\n::error::identity")
                self.assertIn("no-skip-ci", str(raised.exception))
                self.assertNotIn("secret", str(raised.exception))
                self.assertNotIn("\x1b", str(raised.exception))
                self.assertNotIn("\n::error", str(raised.exception))


class RealPinnedToolsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix="hexalith-real-guard-test-")
        cls.addClassCleanup(cls.temporary.cleanup)
        with patch.dict(os.environ, {"NODE_OPTIONS": "--require=/module/evil.js",
                "NODE_PATH": "/module", "NPM_CONFIG_USERCONFIG": "/module/.npmrc",
                "NPM_CONFIG_REGISTRY": "https://invalid.example", "ARBITRARY_TOKEN": "private"}):
            cls.tools = guard_tools.Tools(cls.temporary.name)

    def test_real_locked_versions_and_yaml_syntax(self):
        lock = json.loads((Path(self.temporary.name) / "package-lock.json").read_text())
        for package, version in (("@commitlint/cli", "21.3.0"), ("@commitlint/config-conventional", "21.3.0"), ("js-yaml", "5.5.0")):
            self.assertEqual(version, lock["packages"]["node_modules/" + package]["version"])
        for text in ('runs: {using: composite, steps: [{run: "echo yes", shell: bash}]}',
                     '{"runs":{"using":"composite","steps":[]}}',
                     'step: &step {run: echo yes, shell: bash}\nruns: {using: composite, steps: [*step]}'):
            self.assertIsInstance(self.tools.parse_yaml(text)["runs"], dict)
        for text in ('runs: x\nruns: y', 'x: !!js/function >\n  evil', '---\nx: 1\n---\ny: 2'):
            with self.assertRaises(state.ExpectedStateError):
                self.tools.parse_yaml(text)

    def test_yaml_alias_expansion_fails_closed_before_unbounded_python_capture(self):
        text = "a0: &a0 [x,x,x,x,x]\n"
        for number in range(1, 8):
            text += f"a{number}: &a{number} [" + ",".join([f"*a{number - 1}"] * 5) + "]\n"
        with self.assertRaisesRegex(state.ExpectedStateError, "parser output exceeds size limit"):
            self.tools.parse_yaml(text)

    def _batch_outcomes(self, messages):
        payload = json.dumps({
            "mode": "lint-messages",
            "items": [{"message": message, "identity": f"item {index}"} for index, message in enumerate(messages)],
        })
        output = self.tools._run(["node", str(guard_tools.SOURCE / "guard_batch.mjs")], "commitlint", payload)
        return json.loads(output)["outcomes"]

    def test_real_effective_conventional_rules_and_length_boundaries(self):
        good = [f"{kind}: subject\n" for kind in ("build", "ci", "docs", "feat", "fix", "perf", "refactor", "revert", "style", "test")]
        good += ["fix: " + "x" * 195, "fix: subject\n\n" + "x" * 200,
                 "fix: subject\n\nRefs: " + "x" * 94,
                 "fix: subject\n\nhttps://example.invalid/" + "x" * 220]
        # Prove single-message CLI invocation alongside batch evaluation of all cases.
        self.tools.lint_message(good[0], "valid fixture")
        self.tools.lint_messages([(message, f"valid fixture {index}") for index, message in enumerate(good)])
        bad = [("chore: subject", "type-enum"), ("FIX: subject", "type-case"),
               ("fix: Subject", "subject-case"), ("fix: subject.", "subject-full-stop"),
               ("fix:", "subject-empty"), ("subject", "type-empty"),
               ("fix: " + "x" * 196, "header-max-length"),
               ("fix: subject\n\n" + "x" * 201, "body-max-line-length"),
               ("fix: subject\n\nRefs: " + "x" * 95, "footer-max-line-length"),
               ("Merge branch topic", "type-empty")]
        with self.assertRaisesRegex(state.ExpectedStateError, bad[0][1]):
            self.tools.lint_message(bad[0][0], "invalid fixture")
        outcomes = self._batch_outcomes([message for message, _ in bad])
        for (message, rule), outcome in zip(bad, outcomes, strict=True):
            with self.subTest(rule=rule, message=message):
                self.assertFalse(outcome["valid"])
                self.assertIn(rule, outcome["rules"])

    def test_module_npm_and_commitlint_code_cannot_execute(self):
        with tempfile.TemporaryDirectory(prefix="hexalith-poison-module-") as module:
            module = Path(module)
            marker = module / "executed"
            script = f"require('node:fs').writeFileSync({json.dumps(str(marker))}, 'unsafe')"
            (module / "package.json").write_text(json.dumps({"scripts": {"preinstall": "node evil.cjs"},
                "commitlint": {"plugins": ["./evil.cjs"]}}))
            (module / "evil.cjs").write_text(script)
            (module / "commitlint.config.cjs").write_text(script)
            (module / ".npmrc").write_text("registry=https://invalid.example\nignore-scripts=false\n")
            previous = Path.cwd()
            try:
                os.chdir(module)
                self.tools.lint_message("fix: trusted policy\n", "poison module control")
                self.tools.parse_yaml("runs: {using: composite, steps: []}")
            finally:
                os.chdir(previous)
            self.assertFalse(marker.exists())

    def test_real_guard_push_pr_and_selected_merge_enforce_the_actual_cli_policy(self):
        def fixture(directory):
            repository = Repository(Path(directory) / "workspace")
            prefix = state.SAMPLE_ROOT
            data = json.dumps(configuration(solution="none"))
            repository.write(prefix + "/.github/hexalith-ci.json", data)
            repository.write(prefix + "/expected-source/rendered/Hexalith.Sample/.github/hexalith-ci.json", data)
            repository.write(prefix + "/expected-source/rendered/Hexalith.Sample.perimeter.json", json.dumps({
                "schema": "hexalith.perimeter.v1", "entries": [{"kind": "whole", "path": ".github/hexalith-ci.json"}]}))
            repository.write(".github/actions/dormant/action.yml",
                "runs: {using: composite, steps: [{run: echo safe, shell: bash}]}\n")
            return repository, repository.commit()

        def commit(repository, message):
            repository.command("commit", "--allow-empty", "-qm", message)
            return repository.command("rev-parse", "HEAD")

        def run(repository, name, event):
            outputs = {}
            index = (repository.root / ".git/index").read_bytes()
            try:
                return guard.run(repository.root, repository=BUILDS, module_root=state.SAMPLE_ROOT,
                    expected_source=state.SAMPLE_ROOT + "/expected-source", event_name=name, event=event,
                    emit=outputs.update, tool_factory=lambda _directory: self.tools)
            finally:
                self.assertEqual({"drift": "false"}, outputs)
                self.assertEqual(index, (repository.root / ".git/index").read_bytes())

        with tempfile.TemporaryDirectory() as directory:
            repository, base = fixture(directory)
            first = commit(repository, "fix: earlier event change\n\ncomplete body\n")
            head = commit(repository, "feat: later event change\n")
            run(repository, "push", {"before": base, "after": head})
            repository.command("switch", "-qc", "unrelated", base)
            commit(repository, "chore: unrelated creation-push history")
            repository.command("switch", "main")
            run(repository, "push", {"before": "0" * 40, "after": head})
            repository.command("switch", "-qc", "target", base)
            commit(repository, "fix: target advance")
            repository.command("merge", "--no-ff", head, "-m", "Merge pull request #123 [skip ci]")
            synthetic = repository.command("rev-parse", "HEAD")
            event = {"pull_request": {"base": {"sha": base}, "head": {"sha": head}, "title": "fix: pull request title"}}
            run(repository, "pull_request", event)  # The forbidden checkout message is outside event range.
            event["pull_request"]["title"] = "fix: pull request title [skip actions]"
            with self.assertRaisesRegex(state.ExpectedStateError, "pull request title: commitlint no-skip-ci"):
                run(repository, "pull_request", event)
            with self.assertRaisesRegex(state.ExpectedStateError, "commit " + synthetic + ":.*no-skip-ci"):
                run(repository, "push", {"before": head, "after": synthetic})
        with tempfile.TemporaryDirectory() as directory:
            repository, base = fixture(directory)
            earlier = commit(repository, "chore: forbidden earlier type")
            head = commit(repository, "fix: valid latest commit")
            with self.assertRaisesRegex(state.ExpectedStateError, "commit " + earlier + ": commitlint type-enum"):
                run(repository, "push", {"before": base, "after": head})
            with self.assertRaisesRegex(state.ExpectedStateError, "commit " + earlier + ": commitlint type-enum"):
                run(repository, "push", {"before": "0" * 40, "after": head})

    def test_planning_ids_are_rejected_in_scope_or_subject_by_both_configs(self):
        root = guard_tools.SOURCE.parents[1]
        rejected = [
            message
            for identifier in ("Story 2.7", "epic-2", "FR-13", "nfr-9", "UJ-2", "SM-1", "story-2-7")
            for message in (f"docs: update guide for {identifier}", f"fix({identifier.lower()}): update guide")
        ]
        # Verify real single-message CLI wiring for both guard and root configs.
        with self.assertRaisesRegex(state.ExpectedStateError, "no-planning-id"):
            self.tools.lint_message(rejected[0], "commit fixture")
        cli_result = subprocess.run(["node", str(root / "node_modules/@commitlint/cli/cli.js"),
            "--config", str(root / "commitlint.config.mjs"), "--color=false"], cwd=root,
            input=rejected[0], text=True, capture_output=True)
        self.assertNotEqual(0, cli_result.returncode)
        self.assertIn("no-planning-id", cli_result.stdout)

        # Evaluate every planning-ID pattern against both guard and root commitlint configs in one batch each.
        guard_outcomes = self._batch_outcomes(rejected)
        root_probe = (
            "import { createRequire } from 'node:module';\n"
            "import { pathToFileURL } from 'node:url';\n"
            "const req = createRequire(process.argv[1]);\n"
            "const load = (await import(pathToFileURL(req.resolve('@commitlint/load')).href)).default;\n"
            "const lint = (await import(pathToFileURL(req.resolve('@commitlint/lint')).href)).default;\n"
            "const loaded = await load({}, { file: process.argv[2], cwd: process.cwd() });\n"
            "const opts = { parserOpts: loaded.parserPreset?.parserOpts || {}, plugins: loaded.plugins || {}, "
            "ignores: loaded.ignores || [], defaultIgnores: loaded.defaultIgnores !== false };\n"
            "const messages = JSON.parse(process.argv[3]);\n"
            "const out = [];\n"
            "for (const message of messages) {\n"
            "  const report = await lint(message, loaded.rules, opts);\n"
            "  out.push({ valid: report.valid, rules: report.errors.map((e) => e.name) });\n"
            "}\n"
            "process.stdout.write(JSON.stringify(out));\n"
        )
        root_eval = subprocess.run(
            ["node", "--input-type=module", "-e", root_probe,
             str(root / "package.json"), str(root / "commitlint.config.mjs"), json.dumps(rejected)],
            cwd=root, text=True, capture_output=True, check=True,
        )
        root_outcomes = json.loads(root_eval.stdout)
        for message, guard_outcome, root_outcome in zip(rejected, guard_outcomes, root_outcomes, strict=True):
            with self.subTest(message=message):
                self.assertFalse(guard_outcome["valid"])
                self.assertIn("no-planning-id", guard_outcome["rules"])
                self.assertFalse(root_outcome["valid"])
                self.assertIn("no-planning-id", root_outcome["rules"])

        allowed = ("docs(readme): describe SDK 11.0.101", "fix(history): retain v2.7.0",
                   "fix(storybook): update examples", "build: update dependencies\n\nRefs: FR-123")
        self.tools.lint_messages([(message, f"allowed fixture {index}") for index, message in enumerate(allowed)])

    def test_real_skip_rule_uses_raw_message_and_root_uses_same_policy(self):
        skip_messages = [
            message
            for marker in ("[skip ci]", "[ci skip]", "[no ci]", "[skip actions]", "[actions skip]", "skip-checks: false")
            for message in ("fix: subject\n\n" + marker, "Merge branch topic\n\n" + marker)
        ]
        with self.assertRaisesRegex(state.ExpectedStateError, "no-skip-ci"):
            self.tools.lint_message(skip_messages[0], "commit fixture")
        for message, outcome in zip(skip_messages, self._batch_outcomes(skip_messages), strict=True):
            with self.subTest(message=message):
                self.assertFalse(outcome["valid"])
                self.assertIn("no-skip-ci", outcome["rules"])
        root = guard_tools.SOURCE.parents[1]
        result = subprocess.run(["node", str(root / "node_modules/@commitlint/cli/cli.js"),
            "--config", str(root / "commitlint.config.mjs"), "--color=false"], cwd=root,
            input="fix: subject\n\nskip-checks: false\n", text=True, capture_output=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("no-skip-ci", result.stdout)

    def test_real_commitlint_blocks_drift_true_for_bundled_commit_policy_violations(self):
        from test_expected_state import LocalTransport, REPOSITORY
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = Repository(root / "workspace")
            delivered = Repository(root / "delivered")
            builds = Repository(root / "builds")
            builds.write("data", "trusted")
            builds.commit()
            config = json.dumps(configuration(solution="none"))
            workspace.write(".github/hexalith-ci.json", config)
            workspace.write(".github/dependabot.yml", "version: 2\n")
            base = workspace.commit()
            delivered.write("rendered/Fixture/.github/hexalith-ci.json", config)
            delivered.write("rendered/Fixture/.github/dependabot.yml", "version: 2\n")
            delivered.write("rendered/Fixture.perimeter.json", json.dumps({
                "schema": "hexalith.perimeter.v1",
                "entries": [
                    {"kind": "whole", "path": ".github/hexalith-ci.json"},
                    {"kind": "whole", "path": ".github/dependabot.yml"},
                ],
            }))
            delivered.commit()
            delivered.command("branch", "delivered/Fixture")
            transport = LocalTransport(delivered, builds)

            for label, messages, expected_rule in (
                ("single-planning-id", ["docs: implement story 2.13 bypass"], "no-planning-id"),
                ("multi-commit-planning-id", ["fix(epic-2): early violation", "fix: later dependabot drift"], "no-planning-id"),
                ("bundled-skip-ci", ["fix: dependabot drift\n\n[skip ci]"], "no-skip-ci"),
                ("bundled-invalid-type", ["chore: dependabot drift"], "type-enum"),
            ):
                with self.subTest(label=label):
                    workspace.command("reset", "--hard", base)
                    for index, message in enumerate(messages):
                        if index == len(messages) - 1:
                            workspace.write(".github/dependabot.yml", "version: 99\n")
                        else:
                            workspace.write("product.txt", message)
                        workspace.command("add", "--all")
                        workspace.command("commit", "-qm", message)
                    head = workspace.command("rev-parse", "HEAD")
                    outputs = {}
                    with self.assertRaisesRegex(state.ExpectedStateError, expected_rule):
                        guard.run(workspace.root, repository=REPOSITORY, ref=head, transport=transport,
                                  emit=outputs.update, event_name="push", event={"before": base, "after": head},
                                  tool_factory=lambda _directory: self.tools)
                    self.assertEqual({"drift": "false"}, outputs)

            # Control: clean conventional commit with dependabot drift emits drift=true.
            workspace.command("reset", "--hard", base)
            workspace.write(".github/dependabot.yml", "version: 99\n")
            workspace.command("add", "--all")
            workspace.command("commit", "-qm", "fix: clean conventional commit")
            head = workspace.command("rev-parse", "HEAD")
            outputs = {}
            with self.assertRaisesRegex(state.ExpectedStateError, "dependabot\\.yml"):
                guard.run(workspace.root, repository=REPOSITORY, ref=head, transport=transport,
                          emit=outputs.update, event_name="push", event={"before": base, "after": head},
                          tool_factory=lambda _directory: self.tools)
            self.assertEqual({"drift": "true"}, outputs)

    def test_batch_lint_messages_and_parse_yaml_match_single_item_policy(self):
        self.assertTrue(self.tools._has_real_batch_runtime())
        self.tools.lint_messages([
            ("fix: first valid commit\n", "commit 1"),
            ("feat(scope): second valid commit\n\nRefs: FR-123\n", "commit 2"),
        ])
        for items, expected in (
            ([("fix: ok\n", "commit 1"), ("chore: bad type\n", "commit 2")], "commit 2: commitlint type-enum"),
            ([("fix: ok\n", "commit 1"), ("docs: implement story 2.7\n", "commit 2")], "commit 2: commitlint no-planning-id"),
            ([("fix: ok\n\n[skip ci]\n", "commit 1"), ("fix: second\n", "commit 2")], "commit 1: commitlint no-skip-ci"),
            ([("   \n", "commit 1")], "commit 1: commitlint tool failed"),
        ):
            with self.subTest(expected=expected), self.assertRaisesRegex(state.ExpectedStateError, expected):
                self.tools.lint_messages(items)

        bomb = "a0: &a0 [x,x,x,x,x]\n"
        for number in range(1, 8):
            bomb += f"a{number}: &a{number} [" + ",".join([f"*a{number - 1}"] * 5) + "]\n"
        outcomes = self.tools.parse_yaml_batch([
            'runs: {using: composite, steps: [{run: "echo yes", shell: bash}]}',
            'runs: x\nruns: y',
            '[]',
            bomb,
        ])
        self.assertTrue(outcomes[0][0])
        self.assertIsInstance(outcomes[0][1], dict)
        self.assertFalse(outcomes[1][0])
        self.assertFalse(outcomes[2][0])
        self.assertIn("one mapping document", str(outcomes[2][1]))
        self.assertFalse(outcomes[3][0])
        self.assertIn("output exceeds size limit", str(outcomes[3][1]))

    def test_local_verified_cache_reuses_install_and_detects_tampering(self):
        with tempfile.TemporaryDirectory(prefix="hexalith-guard-cache-test-") as cache_root:
            cache_path = Path(cache_root) / "cache"
            factory = guard_tools.local_tool_factory(cache_dir=cache_path)
            # First invocation populates the verified cache via real npm ci + audit signatures.
            with tempfile.TemporaryDirectory() as scratch1:
                tools1 = factory(Path(scratch1))
                tools1.lint_messages([("fix: cold install\n", "commit 1")])
            entries = [p for p in cache_path.iterdir() if p.is_dir() and not p.name.startswith(".")]
            self.assertEqual(1, len(entries))
            entry_dir = entries[0]
            self.assertTrue((entry_dir / guard_tools.MANIFEST_NAME).is_file())

            # Second invocation reuses the verified cache without running npm at all.
            with tempfile.TemporaryDirectory() as scratch2, \
                    patch.object(guard_tools.Tools, "__init__", side_effect=AssertionError("unexpected reinstall")):
                tools2 = factory(Path(scratch2))
                tools2.lint_messages([("feat: warm cache hit\n", "commit 2")])
                self.assertIsInstance(tools2.parse_yaml("runs: {using: composite, steps: []}"), dict)

            # Tampering a cached file invalidates the manifest and forces a clean reinstall.
            target = entry_dir / "node_modules/js-yaml/package.json"
            original_bytes = target.read_bytes()
            target.write_bytes(original_bytes + b" ")
            reinstalls = []
            real_init = guard_tools.Tools.__init__

            def spy_init(self_tool, directory):
                reinstalls.append(directory)
                return real_init(self_tool, directory)

            with tempfile.TemporaryDirectory() as scratch3, \
                    patch.object(guard_tools.Tools, "__init__", spy_init):
                tools3 = factory(Path(scratch3))
                tools3.lint_messages([("fix: reinstalled after tamper\n", "commit 3")])
            self.assertEqual(1, len(reinstalls))
            self.assertEqual(original_bytes, target.read_bytes())

            # Disabling cache via env or flag returns the disposable Tools class directly.
            self.assertIs(guard_tools.Tools, guard_tools.local_tool_factory(cache_dir=cache_path, use_cache=False))
            with patch.dict(os.environ, {guard_tools.NO_CACHE_ENV: "1"}):
                self.assertIs(guard_tools.Tools, guard_tools.local_tool_factory(cache_dir=cache_path))
