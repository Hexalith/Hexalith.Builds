"""Execute prepare composites, including real PowerShell, with command controls.

External checkout/setup actions and SDK executable doubles are labeled controls;
Windows runner evidence is provided separately by hosted CI.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

import test_ci_environment
from test_ci_environment import CompositeHarness
import test_ci_pipeline as FIXTURE


ROOT = FIXTURE.ROOT
ACTION = ROOT / "Github/prepare"


class PrepareTests(unittest.TestCase):
    def setUp(self):
        self.fixture = FIXTURE.SubprocessPipelineTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root
        self.external = []
        self.fail_external = ""
        self.inputs = {"solution": "Fixture.slnx", "global-json": "global.json", "submodules": "[]"}
        self.environment = self.fixture.environment.copy()
        self.environment.pop("CI_STAGE_STATE", None)
        self.save()

    def save(self):
        (self.root / ".github/hexalith-ci.json").write_text(json.dumps(self.fixture.document))
        (self.root / "fake-sdk.json").write_text(json.dumps(self.fixture.data))

    def external_control(self, reference, inputs, environment):
        """Observe parameters at checkout/setup boundaries, never simulate hosting."""
        self.external.append((reference, inputs))
        if reference.startswith("actions/checkout@"):
            self.assertIs(inputs["submodules"].lower() == "false", True)
            self.assertEqual("false", inputs["persist-credentials"].lower())
        elif reference.startswith("actions/setup-dotnet@"):
            self.assertEqual(self.inputs["global-json"], inputs["global-json-file"])
            self.assertTrue((self.root / inputs["global-json-file"]).is_file())
        else:
            self.fail(f"unexpected external action: {reference}")
        return 47 if reference.startswith(self.fail_external) and self.fail_external else 0

    def invoke(self, os_name="Windows", *, inputs=None, dapr_archive=None, runner_environment="github-hosted"):
        self.save()
        return CompositeHarness(self.root, self.environment, runner_os=os_name,
                                runner_environment=runner_environment,
                                dapr_archive=dapr_archive,
                                external_action=self.external_control).run_action(
                                    ACTION, self.inputs if inputs is None else inputs)

    def commands(self):
        return self.fixture.commands()

    def test_hosted_windows_enables_long_paths_before_the_external_checkout_boundary(self):
        def checkout(reference, inputs, environment):
            if reference.startswith("actions/checkout@"):
                observed = subprocess.run(["git", "config", "--global", "--type=bool", "--get", "core.longpaths"],
                                          env=environment, capture_output=True, text=True, check=True)
                self.assertEqual("true", observed.stdout.strip())
                self.assertTrue(Path(environment["GIT_CONFIG_GLOBAL"]).is_relative_to(self.root))
            return self.external_control(reference, inputs, environment)
        result = CompositeHarness(self.root, self.environment, runner_os="Windows", external_action=checkout).run_action(ACTION, self.inputs)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(2, len(self.external))

    def test_failed_windows_long_path_configuration_prevents_checkout_and_product(self):
        harness = CompositeHarness(self.root, self.environment, runner_os="Windows", external_action=self.external_control)
        invalid = self.root / "invalid-global-config"
        invalid.mkdir()
        harness.environment["GIT_CONFIG_GLOBAL"] = str(invalid)
        result = harness.run_action(ACTION, self.inputs)
        self.assertNotEqual(0, result.returncode)
        self.assertEqual([], self.external)
        self.assertEqual([], self.commands())

    def test_self_hosted_windows_does_not_change_global_git_configuration(self):
        harness = CompositeHarness(self.root, self.environment, runner_os="Windows", runner_environment="self-hosted",
                                   external_action=self.external_control)
        config = Path(harness.environment["GIT_CONFIG_GLOBAL"])
        config.write_text("[core]\n\tlongpaths = false\n")
        before = config.read_bytes()
        result = harness.run_action(ACTION, self.inputs)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(before, config.read_bytes())

    def test_request_entrypoint_refuses_missing_invalid_digest_and_source_before_preparation(self):
        for digest, source in (("", "a" * 40), ("A" * 64, "a" * 40), ("a" * 63, "a" * 40),
                               ("a" * 64, "b" * 40)):
            with self.subTest(digest=digest, source=source):
                environment = dict(self.environment, CI_PREPARE_ENVIRONMENT="preserve", CI_AUTHORITY_SHA256=digest,
                                   CI_SOURCE_SHA=source, GITHUB_SHA="a" * 40,
                                   GITHUB_WORKSPACE=str(self.root / "missing-workspace"))
                result = subprocess.run([sys.executable, "-I", "-S", "-B", str(ACTION / "prepare_linux.py"),
                                         "--phase", "request"], env=environment, text=True, capture_output=True, check=False)
                self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
                self.assertEqual([], self.commands())
                self.assertFalse((self.root / "missing-workspace").exists())
                self.assertFalse((self.root / "build-completed").exists())

    def test_request_entrypoint_accepts_exact_digest_and_source_without_preparation(self):
        environment = dict(self.environment, CI_PREPARE_ENVIRONMENT="preserve", CI_AUTHORITY_SHA256="a" * 64,
                           CI_SOURCE_SHA="b" * 40, GITHUB_SHA="b" * 40,
                           GITHUB_WORKSPACE=str(self.root / "missing-workspace"))
        result = subprocess.run([sys.executable, "-I", "-S", "-B", str(ACTION / "prepare_linux.py"),
                                 "--phase", "request"], env=environment, text=True, capture_output=True, check=False)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual([], self.commands())
        self.assertFalse((self.root / "missing-workspace").exists())
        self.assertFalse((self.root / "build-completed").exists())

    def test_preserve_composite_rejects_request_before_checkout_sdk_or_build(self):
        self.environment["GITHUB_SHA"] = "a" * 40
        for digest, source in (("invalid", "a" * 40), ("a" * 64, "b" * 40)):
            with self.subTest(digest=digest, source=source):
                self.external.clear()
                result = self.invoke("Linux", inputs=dict(self.inputs, environment="preserve",
                                                         **{"authority-sha256": digest, "source-sha": source}))
                self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
                self.assertEqual([], self.external)
                self.assertEqual([], self.commands())
                self.assertFalse((self.root / "build-completed").exists())

    def test_windows_release_flags_one_restore_no_tests_or_environment_or_config_read(self):
        # Invalid module JSON is deliberately unreadable to a config loader.
        self.save = lambda: None
        (self.root / ".github/hexalith-ci.json").write_text("not JSON")
        for name in ("python", "python3"):
            sentinel = self.fixture.bin / name
            sentinel.write_text('#!/bin/sh\nprintf called > "$GITHUB_WORKSPACE/python-invoked"\nexit 79\n')
            sentinel.chmod(0o755)
        result = self.invoke()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertFalse((self.root / "python-invoked").exists())
        commands = self.commands()
        self.assertEqual(["restore", "build"], [command[0] for command in commands])
        for command in commands:
            offset = 3 if command[0] == "build" else 2
            self.assertEqual(FIXTURE.PIPE.build_flags(), command[offset:])
            for flag in (*FIXTURE.EXPECTED_PROPERTIES, *FIXTURE.EXPECTED_ENGINE_FLAGS):
                self.assertIn(flag, command)
        self.assertIn("--no-restore", commands[1])
        self.assertEqual(2, len(self.external))

    def test_macos_consumes_validated_outputs_without_config_read_or_environment(self):
        self.save = lambda: None
        (self.root / ".github/hexalith-ci.json").write_text("not JSON")
        result = self.invoke("macOS")
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        commands = self.commands()
        self.assertEqual(["restore", "build"], [command[0] for command in commands])
        self.assertIn("--no-restore", commands[1])
        for command in commands:
            self.assertTrue(all(flag in command for flag in FIXTURE.EXPECTED_PROPERTIES))
        self.assertEqual(2, len(self.external))

    def test_macos_failed_restore_stops_before_build(self):
        self.fixture.data["failure"] = "restore"
        result = self.invoke("macOS")
        self.assertEqual(17, result.returncode, result.stdout + result.stderr)
        self.assertEqual(["restore"], [command[0] for command in self.commands()])

    def test_platform_builds_additional_tests_outside_solution_with_shared_flags(self):
        project = "test/Outside/Extra.Tests.csproj"
        path = self.root / project
        path.parent.mkdir(parents=True)
        path.write_text("<Project />")
        self.fixture.data["projects"][project] = True
        self.fixture.data["outside_solution"] = [project]
        for platform in ("Windows", "macOS"):
            with self.subTest(platform=platform):
                result = self.invoke(platform, inputs=dict(self.inputs, **{"additional-test-projects": json.dumps([project])}))
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)
                commands = self.commands()
                self.assertEqual(["restore", "build", "sln", "restore", "build"], [args[0] for args in commands])
                self.assertEqual(str(path), commands[-2][1])
                self.assertEqual(str(path), commands[-1][1])
                self.assertIn("--no-restore", commands[-1])
                for command in (commands[-2], commands[-1]):
                    for flag in (*FIXTURE.EXPECTED_PROPERTIES, *FIXTURE.EXPECTED_ENGINE_FLAGS):
                        self.assertIn(flag, command)
                (self.root / "commands.jsonl").unlink()

    def test_platform_does_not_rebuild_additional_project_already_in_solution(self):
        project = "test/Z.Tests/Z.Tests.csproj"
        result = self.invoke(inputs=dict(self.inputs, **{"additional-test-projects": json.dumps([project])}))
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(["restore", "build", "sln"], [args[0] for args in self.commands()])

    def test_platform_additional_paths_fail_before_sdk_or_product(self):
        for index, value in enumerate(("null", "{}", "[true]", '["../outside.csproj"]', '["missing.csproj"]',
                                       '["global.json"]', '["test/Z.Tests/Z.Tests.csproj","test/Z.Tests/Z.Tests.csproj"]')):
            with self.subTest(value=value):
                self.external.clear()
                result = self.invoke(inputs=dict(self.inputs, **{"additional-test-projects": value}),
                                     runner_environment="github-hosted" if index == 0 else "self-hosted")
                self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
                self.assertEqual(1, len(self.external))
                self.assertEqual([], self.commands())

    def test_platform_additional_restore_failure_stops_before_its_build(self):
        project = "test/Outside/Extra.Tests.csproj"
        path = self.root / project
        path.parent.mkdir(parents=True)
        path.write_text("<Project />")
        self.fixture.data["projects"][project] = True
        self.fixture.data["outside_solution"] = [project]
        executable = self.fixture.bin / "dotnet"
        executable.write_text(executable.read_text().replace('command=args[0]',
            'command=args[0]\nif command=="restore" and args[1].endswith("Extra.Tests.csproj"): sys.exit(29)'))
        result = self.invoke(inputs=dict(self.inputs, **{"additional-test-projects": json.dumps([project])}))
        self.assertEqual(29, result.returncode, result.stdout + result.stderr)
        self.assertEqual(["restore", "build", "sln", "restore"], [args[0] for args in self.commands()])

    def test_macos_unsafe_paths_fail_before_sdk_or_build(self):
        result = self.invoke("macOS", inputs=dict(self.inputs, solution="../outside.slnx"))
        self.assertNotEqual(0, result.returncode)
        self.assertEqual(1, len(self.external))
        self.assertEqual([], self.commands())

    def test_windows_prefixed_nested_solution_with_spaces_keeps_sdk_directory(self):
        module = self.root / "Samples/A sample"
        (module / "solutions/nested").mkdir(parents=True)
        (module / "solutions/nested/A sample.slnx").write_text("<Solution />")
        for name in ("global.json", "fake-sdk.json"):
            shutil.copy(self.root / name, module / name)
        self.inputs.update(solution="Samples/A sample/solutions/nested/A sample.slnx",
                           **{"global-json": "Samples/A sample/global.json"})
        result = self.invoke()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        commands = [json.loads(line) for line in (module / "commands.jsonl").read_text().splitlines()]
        self.assertEqual(str(module / "solutions/nested/A sample.slnx"), commands[0][1])
        self.assertTrue((module / "build-completed").is_file())
        self.assertEqual([], self.commands())

    def test_windows_leading_dash_solution_is_an_absolute_argument(self):
        solution = self.root / "-sample.slnx"
        solution.write_text("<Solution />")
        result = self.invoke(inputs=dict(self.inputs, solution=solution.name))
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(["restore", "build"], [args[0] for args in self.commands()])
        self.assertTrue(all(args[1] == str(solution) for args in self.commands()))

    def test_windows_unsafe_missing_or_outside_paths_fail_before_sdk_and_product(self):
        for index, (key, value) in enumerate((("solution", "../outside.slnx"), ("solution", "/tmp/a.slnx"),
                                              ("solution", "C:/a.slnx"), ("solution", "a\\b.slnx"),
                                              ("solution", "bad\nname.slnx"), ("solution", "missing.slnx"),
                                              ("solution", "global.json"), ("global-json", "../global.json"),
                                              ("global-json", "Fixture.slnx"), ("global-json", "missing/global.json"))):
            with self.subTest(key=key, value=value):
                self.external.clear()
                result = self.invoke(inputs=dict(self.inputs, **{key: value}),
                                     runner_environment="github-hosted" if index == 0 else "self-hosted")
                self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
                self.assertEqual(1, len(self.external))
                self.assertEqual([], self.commands())
        (self.root / "another").mkdir()
        shutil.copy(self.root / "global.json", self.root / "another/global.json")
        self.external.clear()
        result = self.invoke(inputs=dict(self.inputs, **{"global-json": "another/global.json"}),
                             runner_environment="self-hosted")
        self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn("Solution escapes the module SDK directory", result.stderr)
        self.assertEqual(1, len(self.external))
        self.assertEqual([], self.commands())

    def test_windows_rejects_symlink_paths_before_sdk(self):
        (self.root / "link").symlink_to(self.root, target_is_directory=True)
        result = self.invoke(inputs=dict(self.inputs, solution="link/Fixture.slnx"))
        self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn("symbolic link or junction", result.stderr)
        self.assertEqual(1, len(self.external))
        self.assertEqual([], self.commands())

    def test_windows_none_skips_sdk_submodules_and_product(self):
        (self.root / "global.json").unlink()
        result = self.invoke(inputs={"solution": "none", "submodules": "[]"})
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual([], self.commands())
        self.assertEqual(1, len(self.external))

    def test_windows_omitted_solution_fails_before_sdk_or_product(self):
        result = self.invoke(inputs={})
        self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn("Unsafe solution path", result.stderr)
        self.assertEqual([], self.commands())
        self.assertEqual(1, len(self.external))

    def test_external_checkout_and_sdk_failure_prevent_all_product_commands(self):
        for os_name in ("Windows", "Linux"):
            for boundary, count in (("actions/checkout@", 1), ("actions/setup-dotnet@", 2)):
                with self.subTest(os_name=os_name, boundary=boundary):
                    self.external.clear()
                    self.fail_external = boundary
                    result = self.invoke(os_name)
                    self.assertEqual(47, result.returncode, result.stdout + result.stderr)
                    self.assertEqual(count, len(self.external))
                    self.assertEqual([], self.commands())

    def test_windows_restore_and_build_failures_preserve_status_without_successor(self):
        for command in ("restore", "build"):
            with self.subTest(command=command):
                (self.root / "commands.jsonl").unlink(missing_ok=True)
                self.fixture.data["failure"] = command
                result = self.invoke()
                self.assertEqual(17, result.returncode, result.stdout + result.stderr)
                self.assertEqual(["restore"] if command == "restore" else ["restore", "build"],
                                 [args[0] for args in self.commands()])

    def git(self, *arguments):
        result = subprocess.run(["git", *arguments], cwd=self.root, capture_output=True, text=True, check=False)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        return result.stdout.strip()

    def submodule_controls(self):
        """Real root declarations/index, with update replaced by an effect double."""
        self.git("init", "-q")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "user.name", "Prepare fixture")
        (self.root / "seed").write_text("seed")
        self.git("add", "seed")
        self.git("commit", "-qm", "fixture")
        revision = self.git("rev-parse", "HEAD")
        for index, path in enumerate(("references/A space", "references/B", "references/Unrequested")):
            self.git("config", "--file", ".gitmodules", f"submodule.module{index}.path", path)
            self.git("config", "--file", ".gitmodules", f"submodule.module{index}.url", "https://example.invalid/repo.git")
            self.git("update-index", "--add", "--cacheinfo", f"160000,{revision},{path}")
        real_git = shutil.which("git")
        executable = self.fixture.bin / "git"
        executable.write_text(f"#!{sys.executable}\n" + f"REAL_GIT={real_git!r}\n" + r'''
import json, os, pathlib, subprocess, sys
args=sys.argv[1:]
if "update" in args and "submodule" in args:
    pathlib.Path("submodules-initialized.json").write_text(json.dumps(args))
    sys.exit(int(os.environ.get("FAIL_SUBMODULE_UPDATE", "0")))
os.execv(REAL_GIT, [REAL_GIT, *args])
''')
        executable.chmod(0o755)

    def test_windows_lf_decoding_selects_only_exact_root_gitlinks(self):
        self.submodule_controls()
        self.inputs["submodules"] = json.dumps(["references/A space", "references/B"])
        result = self.invoke()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        arguments = json.loads((self.root / "submodules-initialized.json").read_text())
        self.assertEqual(["references/A space", "references/B"], arguments[arguments.index("--") + 1:])
        self.assertIn("submodule.recurse=false", arguments)
        self.assertIn("protocol.file.allow=never", arguments)
        self.assertNotIn("--recursive", arguments)
        self.assertNotIn("--remote", arguments)

    def test_windows_initializes_recorded_direct_gitlinks_before_product_commands(self):
        self.check_platform_gitlinks("Windows")

    def test_macos_initializes_recorded_direct_gitlinks_with_windows_policy_present(self):
        self.check_platform_gitlinks("macOS")

    def check_platform_gitlinks(self, platform):
        fixture = FIXTURE.ClassifierAndSubmoduleTests()
        self.addCleanup(fixture.doCleanups)

        def prepare(consumer, environment):
            environment["PATH"] = str(self.fixture.bin) + os.pathsep + environment["PATH"]
            (consumer / "fake-sdk.json").write_text(json.dumps(self.fixture.data))
            self.require_recorded_dependencies_at_product_commands()
            paths = ["references/Hexalith.Builds", "references/Extra dependency"]
            inputs = {"solution": "Fixture.slnx", "global-json": "global.json", "submodules": json.dumps(paths)}

            def external_control(reference, values, environment):
                if reference.startswith("actions/checkout@"):
                    self.assertEqual("false", values["submodules"].lower())
                    self.assertEqual("false", values["persist-credentials"].lower())
                elif reference.startswith("actions/setup-dotnet@"):
                    self.assertEqual("global.json", values["global-json-file"])
                    self.assertTrue((consumer / values["global-json-file"]).is_file())
                    self.assertFalse((consumer / "commands.jsonl").exists())
                else:
                    self.fail(f"unexpected external action: {reference}")
                return 0

            if platform == "macOS":
                inputs["windows-checkout"] = '{"mode":"archive"}'
            result = CompositeHarness(consumer, environment, runner_os=platform,
                                      external_action=external_control).run_action(ACTION, inputs)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            commands = [json.loads(line) for line in (consumer / "commands.jsonl").read_text().splitlines()]
            self.assertEqual(["restore", "build"], [command[0] for command in commands])
            # The shared fixture consumes this output to verify the same requested
            # graph and its real recorded Git revisions after the composite exits.
            return subprocess.CompletedProcess([], result.returncode,
                                               result.stdout + "\n" + json.dumps({"submodules": inputs["submodules"]}),
                                               result.stderr)

        fixture.check_recorded_consumer_gitlinks(prepare)

    def test_windows_invalid_submodules_fail_before_sdk_or_update(self):
        self.submodule_controls()
        (self.root / "ordinary").write_text("ordinary")
        self.git("add", "ordinary")
        self.git("config", "--file", ".gitmodules", "submodule.ordinary.path", "ordinary")
        for index, paths in enumerate((["references/Missing"], ["ordinary"], ["references"],
                                       ["../outside"], ["references/A space", "references/A space"], ["references/B\nordinary"])):
            with self.subTest(paths=paths):
                self.external.clear()
                result = self.invoke(inputs=dict(self.inputs, submodules=json.dumps(paths)),
                                     runner_environment="github-hosted" if index == 0 else "self-hosted")
                self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
                self.assertEqual([], self.commands())
                self.assertEqual(1, len(self.external))
                self.assertFalse((self.root / "submodules-initialized.json").exists())

    def test_windows_control_characters_fail_as_unsafe_before_sdk_or_update(self):
        self.submodule_controls()
        for index, (key, value, message, escaped) in enumerate((
            ("solution", "bad\nname.slnx", "Unsafe solution path", r"bad\u000aname.slnx"),
            ("solution", "bad\n::error::injected.slnx", "Unsafe solution path", r"bad\u000a::error::injected.slnx"),
            ("solution", "bad\x7fname.slnx", "Unsafe solution path", r"bad\u007fname.slnx"),
            ("submodules", json.dumps(["references/B\rx"]), "Unsafe submodule path", r"references/B\u000dx"),
        )):
            with self.subTest(key=key, value=value):
                self.external.clear()
                result = self.invoke(inputs=dict(self.inputs, **{key: value}),
                                     runner_environment="github-hosted" if index == 0 else "self-hosted")
                self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
                self.assertIn(message, result.stderr)
                self.assertIn(escaped, result.stderr)
                self.assertNotIn("\n::error::injected.slnx", result.stderr)
                self.assertEqual([], self.commands())
                self.assertEqual(1, len(self.external))
                self.assertFalse((self.root / "submodules-initialized.json").exists())

    def test_windows_duplicate_declared_paths_fail_before_sdk_or_update(self):
        self.submodule_controls()
        self.git("config", "--file", ".gitmodules", "submodule.again.path", "references/B")
        result = self.invoke(inputs=dict(self.inputs, submodules='["references/B"]'))
        self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn("Duplicate paths in root .gitmodules", result.stderr)
        self.assertEqual([], self.commands())
        self.assertEqual(1, len(self.external))
        self.assertFalse((self.root / "submodules-initialized.json").exists())

    def test_windows_submodule_failure_preserves_status_before_restore(self):
        self.submodule_controls()
        self.environment["FAIL_SUBMODULE_UPDATE"] = "53"
        result = self.invoke(inputs=dict(self.inputs, submodules='["references/B"]'))
        self.assertEqual(53, result.returncode, result.stdout + result.stderr)
        self.assertEqual([], self.commands())

    def test_windows_case_colliding_destinations_fail_before_sdk_or_update(self):
        self.submodule_controls()
        revision = self.git("rev-parse", "HEAD")
        for name, path in (("Upper", "references/A"), ("Lower", "references/a")):
            self.git("config", "--file", ".gitmodules", f"submodule.{name}.path", path)
            self.git("update-index", "--add", "--cacheinfo", f"160000,{revision},{path}")
        result = self.invoke(inputs=dict(self.inputs, submodules='["references/A","references/a"]'))
        self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn("Duplicate direct submodule paths", result.stderr)
        self.assertEqual([], self.commands())
        self.assertEqual(1, len(self.external))
        self.assertFalse((self.root / "submodules-initialized.json").exists())

    def test_windows_exact_gitlink_names_remain_case_sensitive(self):
        self.submodule_controls()
        result = self.invoke(inputs=dict(self.inputs, submodules='["references/b"]'))
        self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn("Submodule is not declared in root .gitmodules: references/b", result.stderr)
        self.assertEqual([], self.commands())
        self.assertEqual(1, len(self.external))

    def test_linux_reuses_loader_build_and_environment_without_tests(self):
        result = self.invoke("Linux", inputs={})
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        commands = self.commands()
        self.assertEqual(1, sum(args[0] == "restore" for args in commands))
        self.assertEqual(1, sum(args[0] == "build" for args in commands))
        self.assertFalse(any(args[0] == "test" for args in commands))
        self.assertTrue((self.root / "build-completed").exists())

    def test_linux_composite_forwards_job_name_and_selects_its_environment_setup(self):
        self.fixture.document.update(registry=True, browsers=True, jobs={"product-check": {
            "runner": "ubuntu-latest", "setup": {"registry": False, "browsers": False}}})
        self.environment.pop("REGISTRY_PULL_USERNAME", None)
        self.environment.pop("REGISTRY_PULL_PASSWORD", None)
        selected = self.invoke("Linux", inputs={"job-name": "product-check"})
        self.assertEqual(0, selected.returncode, selected.stdout + selected.stderr)
        self.assertEqual(["restore", "build"], [args[0] for args in self.commands() if args[0] in ("restore", "build")])
        defaults = self.invoke("Linux", inputs={})
        self.assertNotEqual(0, defaults.returncode)
        self.assertIn("pull-only username and password", defaults.stderr)
        unknown = self.invoke("Linux", inputs={"job-name": "not-enabled"})
        self.assertNotEqual(0, unknown.returncode)
        self.assertIn("custom job is not enabled", unknown.stderr)

    def test_linux_prefixed_nested_module_uses_its_sdk_cwd_and_environment(self):
        prefix = "Samples/A sample"
        module = self.root / prefix
        solution = "solutions/nested/A sample.slnx"
        (module / solution).parent.mkdir(parents=True)
        (module / solution).write_text("<Solution />")
        (module / ".github").mkdir()
        document = dict(self.fixture.document, buildsTag="v1.0.0", solution=solution, dapr=True, registry=True)
        (module / ".github/hexalith-ci.json").write_text(json.dumps(document))
        self.fixture.document["solution"] = "none"
        self.fixture.data["projects"]["test/Fixture.E2E.Tests.csproj"] = True
        (module / "fake-sdk.json").write_text(json.dumps(self.fixture.data))
        shutil.copy(self.root / "global.json", module / "global.json")
        # `dotnet sln list` reports paths relative to the nested solution,
        # while project evaluation and product commands run in the SDK directory.
        listing = 'print("\\n".join(project for project in data["projects"] if project not in data.get("outside_solution", [])))'
        self.assertIn(listing, FIXTURE.FAKE_DOTNET)
        (self.fixture.bin / "dotnet").write_text(f"#!{sys.executable}\n" + FIXTURE.FAKE_DOTNET.replace(
            listing,
            'print("\\n".join(os.path.relpath(root / project, root / "solutions/nested") for project in data["projects"] if project not in data.get("outside_solution", [])))'))
        for project in self.fixture.data["projects"]:
            target = module / project
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("<Project />")
        output = module / "test/A space/bin/Release/net11.0"
        (output / ".playwright/package").mkdir(parents=True)
        (output / "playwright.ps1").write_text("# tooling")
        (output / "Microsoft.Playwright.dll").touch()
        (output / ".playwright/package/package.json").write_text('{"version":"1.64.1"}')
        for name in ("pwsh", "docker"):
            executable = self.fixture.bin / name
            executable.write_text(f"#!{sys.executable}\n" + r'''
import datetime, json, os, pathlib, sys
root=pathlib.Path.cwd()
name=pathlib.Path(sys.argv[0]).name
args=sys.argv[1:]
if name=="docker":
    now=datetime.datetime.now(datetime.timezone.utc).isoformat()
    if args[:2]==["volume", "ls"]:
        print("old-volume")
        sys.exit(0)
    if args[:2]==["ps", "--all"]:
        print("a"*64)
        if (root / "dapr-initialized").exists():
            print("b"*64)
        sys.exit(0)
    if args[0]=="inspect":
        print(json.dumps([{"Id":"b"*64,"Name":"/dapr_redis","Created":now,"State":{"Running":True},
            "Config":{"Image":"redis:7","Env":["private-marker"]},
            "Mounts":[{"Type":"volume","Name":"fresh-volume","Source":"/var/lib/docker/volumes/fresh-volume/_data",
                       "Destination":"/data","RW":True}]}]))
        sys.exit(0)
    if args[:2]==["volume", "inspect"]:
        print(json.dumps([{"Name":"fresh-volume","Driver":"local","Scope":"local","CreatedAt":now,
                           "Mountpoint":"/var/lib/docker/volumes/fresh-volume/_data"}]))
        sys.exit(0)
assert (root / "build-completed").read_text()=="Release"
with (root / "setup-effects.jsonl").open("a") as stream:
    stream.write(json.dumps({"tool":name, "cwd":str(root),
        "environment":{key:os.environ.get(key) for key in ("CI_MODULE_ROOT", "CI_ENVIRONMENT_SOLUTION",
            "CI_ENVIRONMENT_DAPR", "CI_ENVIRONMENT_BROWSERS", "CI_ENVIRONMENT_REGISTRY")}})+"\n")
''')
            executable.chmod(0o755)
        self.inputs["global-json"] = f"{prefix}/global.json"
        self.environment.update(REGISTRY_PULL_USERNAME="pull-only", REGISTRY_PULL_PASSWORD="synthetic",
                                GITHUB_REPOSITORY=FIXTURE.BUILDS, GITHUB_RUN_ID="1234",
                                GITHUB_RUN_ATTEMPT="2", GITHUB_JOB="ci")
        result = self.invoke("Linux", inputs={"module-root": prefix},
                             dapr_archive=test_ci_environment.EnvironmentTests.controlled_dapr_archive(self))
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(["init --runtime-version 1.19.3"], (module / "dapr-events").read_text().splitlines())
        self.assertEqual(f"{prefix}/global.json", self.external[1][1]["global-json-file"])
        commands = [json.loads(line) for line in (module / "commands.jsonl").read_text().splitlines()]
        self.assertEqual(["restore", "build"], [args[0] for args in commands if args[0] in ("restore", "build")])
        expected_solution = str((module / solution).resolve())
        self.assertEqual([expected_solution, expected_solution],
                         [args[1] for args in commands if args[0] in ("restore", "build")])
        self.assertFalse(any(args[0] == "test" for args in commands))
        self.assertEqual([], self.commands())
        effects = [json.loads(line) for line in (module / "setup-effects.jsonl").read_text().splitlines()]
        self.assertEqual(["pwsh", "docker"], [effect["tool"] for effect in effects])
        for effect in effects:
            self.assertEqual(str(module), effect["cwd"])
            self.assertEqual({"CI_MODULE_ROOT": prefix, "CI_ENVIRONMENT_SOLUTION": f"{prefix}/{solution}",
                              "CI_ENVIRONMENT_DAPR": "true" if effect["tool"] == "pwsh" else None,
                              "CI_ENVIRONMENT_BROWSERS": "true" if effect["tool"] == "pwsh" else None,
                              "CI_ENVIRONMENT_REGISTRY": "true"}, effect["environment"])

    def test_harness_evaluates_always_and_failure_conditions_after_failure(self):
        harness = CompositeHarness(self.root, self.environment, external_action=self.external_control)
        result = harness.steps([
            {"shell": "bash", "run": "exit 23"},
            {"shell": "bash", "run": "touch skipped-default"},
            {"if": "success()", "shell": "bash", "run": "touch skipped-success"},
            {"if": "failure()", "shell": "bash", "run": "touch ran-failure"},
            {"if": "always()", "shell": "bash", "run": "touch ran-always"},
        ], harness.context, harness.environment)
        self.assertEqual(23, result.returncode, result.stdout + result.stderr)
        self.assertFalse((self.root / "skipped-default").exists())
        self.assertFalse((self.root / "skipped-success").exists())
        self.assertTrue((self.root / "ran-failure").exists())
        self.assertTrue((self.root / "ran-always").exists())

    def require_recorded_dependencies_at_product_commands(self):
        executable = self.fixture.bin / "dotnet"
        # Check the real checkout contents before every SDK command, so an
        # omitted --init cannot hide behind an apparently successful Git update.
        executable.write_text(f"#!{sys.executable}\n" + r'''
from pathlib import Path
for path in ("references/Hexalith.Builds", "references/Extra dependency"):
    checkout=Path(path)
    assert (checkout / ".git").is_file()
    assert (checkout / "revision").read_text()=="recorded commit"
    assert not (checkout / "references/Nested/.git").exists()
    assert not (checkout / "references/Nested/revision").exists()
assert not Path("references/Unused/.git").exists()
assert not Path("references/Unused/revision").exists()
''' + FIXTURE.FAKE_DOTNET)
        executable.chmod(0o755)

    def test_linux_entrypoint_initializes_recorded_direct_gitlinks_before_build(self):
        fixture = FIXTURE.ClassifierAndSubmoduleTests()
        self.addCleanup(fixture.doCleanups)

        def prepare(consumer, environment):
            environment.update(CI_REPOSITORY="Example/Consumer", GITHUB_WORKSPACE=str(consumer),
                               PATH=str(self.fixture.bin) + os.pathsep + environment["PATH"])
            (consumer / "fake-sdk.json").write_text(json.dumps(self.fixture.data))
            for project in self.fixture.data["projects"]:
                target = consumer / project
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("<Project />")
            self.require_recorded_dependencies_at_product_commands()
            prepared = subprocess.run([sys.executable, "-I", "-S", str(ACTION / "prepare_linux.py"),
                                       "--phase", "prepare"], env=environment,
                                      text=True, capture_output=True, check=False)
            self.assertEqual(0, prepared.returncode, prepared.stdout + prepared.stderr)
            self.assertFalse((consumer / "commands.jsonl").exists())
            built = subprocess.run([sys.executable, "-I", "-S", str(ACTION / "prepare_linux.py"),
                                    "--phase", "build"], env=environment,
                                   text=True, capture_output=True, check=False)
            self.assertEqual(0, built.returncode, built.stdout + built.stderr)
            commands = [json.loads(line) for line in (consumer / "commands.jsonl").read_text().splitlines()]
            self.assertEqual(["restore", "build"], [command[0] for command in commands[:2]])
            self.assertTrue((consumer / "build-completed").is_file())
            self.assertFalse(any(command[0] == "test" for command in commands))
            return prepared

        fixture.check_recorded_consumer_gitlinks(prepare)

    def test_linux_invalid_config_and_build_failure_stop_before_environment(self):
        self.fixture.document["dapr"] = "false"
        result = self.invoke("Linux")
        self.assertNotEqual(0, result.returncode)
        self.assertEqual([], self.commands())
        self.assertEqual(1, len(self.external))
        self.fixture.document["dapr"] = True
        self.fixture.data["failure"] = "build"
        result = self.invoke("Linux")
        self.assertEqual(17, result.returncode, result.stdout + result.stderr)
        self.assertEqual(["restore", "build"], [args[0] for args in self.commands()])

    def test_linux_none_still_validates_without_sdk_or_environment(self):
        self.fixture.document["solution"] = "none"
        (self.root / "global.json").unlink()
        result = self.invoke("Linux")
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual([], self.commands())
        self.assertEqual(1, len(self.external))
        self.fixture.document["hooks"] = ["after-unit-tests"]
        result = self.invoke("Linux")
        self.assertNotEqual(0, result.returncode)

    def test_linux_environment_failure_stops_following_custom_action(self):
        self.fixture.document["registry"] = True
        self.environment.update(REGISTRY_PULL_USERNAME="pull-only", REGISTRY_PULL_PASSWORD="synthetic")
        executable = self.fixture.bin / "docker"
        executable.write_text(f"#!{sys.executable}\n" + r'''
import pathlib, sys
assert (pathlib.Path.cwd() / "build-completed").read_text()=="Release"
sys.exit(71)
''')
        executable.chmod(0o755)
        successor = self.root / ".github/actions/successor"
        successor.mkdir(parents=True)
        (successor / "action.yml").write_text(
            "runs:\n  using: composite\n  steps:\n    - shell: bash\n      run: touch successor-ran\n")
        self.save()
        harness = CompositeHarness(self.root, self.environment, external_action=self.external_control)
        result = harness.steps([{"uses": "$/Github/prepare"}, {"uses": "./.github/actions/successor"}],
                               harness.context, harness.environment)
        self.assertEqual(71, result.returncode, result.stdout + result.stderr)
        self.assertFalse((self.root / "successor-ran").exists())
        self.assertEqual(["restore", "build"], [args[0] for args in self.commands() if args[0] in ("restore", "build")])

    def test_linux_environment_inference_setup_once_after_build_no_hooks(self):
        self.fixture.data["projects"]["test/Fixture.E2E.Tests.csproj"] = True
        (self.root / "test/Fixture.E2E.Tests.csproj").write_text("<Project />")
        self.fixture.document["hooks"] = ["after-unit-tests"]
        self.fixture.document["registry"] = True
        output = self.root / "test/A space/bin/Release/net11.0"
        (output / ".playwright/package").mkdir(parents=True)
        (output / "playwright.ps1").write_text("# tooling")
        (output / "Microsoft.Playwright.dll").touch()
        (output / ".playwright/package/package.json").write_text('{"version":"1.64.1"}')
        for name in ("pwsh", "docker"):
            command = self.fixture.bin / name
            command.write_text(f"#!{sys.executable}\n" + r'''
import pathlib, sys
root=pathlib.Path.cwd()
assert (root / "build-completed").read_text()=="Release"
with (root / "setup-effects").open("a") as stream:
    stream.write(pathlib.Path(sys.argv[0]).name+"\n")
''')
            command.chmod(0o755)
        self.environment.update(REGISTRY_PULL_USERNAME="pull-only", REGISTRY_PULL_PASSWORD="synthetic")
        result = self.invoke("Linux")
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(["pwsh", "docker"], (self.root / "setup-effects").read_text().splitlines())
        self.assertFalse(any(args[0] == "test" for args in self.commands()))

    def test_root_sample_actions_execute_built_tests_and_propagate_failure(self):
        module = self.root / "Samples/Hexalith.Sample"
        module.mkdir(parents=True)
        executable = self.fixture.bin / "dotnet"
        executable.write_text(f"#!{sys.executable}\n" + r'''
import json, os, pathlib, sys
args=sys.argv[1:]
assert args[:2]==["test", "--project"]
project=pathlib.Path(args[2])
assert project.is_file()
assert (project.parent / "bin/Release/net11.0" / (project.stem+".dll")).is_file()
assert args[3:]==["--no-build", "--no-restore", "--configuration", "Release", "--stop-on-fail", "off"]
with pathlib.Path("delegated-tests.jsonl").open("a") as stream:
    stream.write(json.dumps(args)+"\n")
sys.exit(int(os.environ.get("FAIL_DELEGATED_TEST", "0")))
''')
        executable.chmod(0o755)
        for name, lane in (("after-unit-tests", "HookTests"), ("sample-windows", "WindowsTests"),
                           ("sample-macos", "MacOSTests")):
            with self.subTest(action=name):
                assembly = module / f"test/Hexalith.Sample.{lane}/bin/Release/net11.0/Hexalith.Sample.{lane}.dll"
                assembly.parent.mkdir(parents=True)
                assembly.touch()
                (module / f"test/Hexalith.Sample.{lane}/Hexalith.Sample.{lane}.csproj").touch()
                target = self.root / f".github/actions/{name}"
                shutil.copytree(ROOT / f".github/actions/{name}", target)
                for code in (0, 61):
                    environment = dict(self.environment, FAIL_DELEGATED_TEST=str(code))
                    def reject_external(reference, inputs, environment):
                        self.fail(f"delegated action invoked external action: {reference}")

                    harness = CompositeHarness(self.root, environment, external_action=reject_external)
                    result = harness.steps([
                        {"uses": f"./.github/actions/{name}"},
                        {"shell": "bash", "run": "touch successor"},
                    ], harness.context, harness.environment)
                    self.assertEqual(code, result.returncode, result.stdout + result.stderr)
                    self.assertEqual(code == 0, (self.root / "successor").exists())
                    (self.root / "successor").unlink(missing_ok=True)
                observed = [json.loads(line) for line in (module / "delegated-tests.jsonl").read_text().splitlines()]
                self.assertEqual(2, len(observed))
                self.assertTrue(all(Path(args[2]).stem == assembly.stem for args in observed))
                (module / "delegated-tests.jsonl").unlink()

    def test_sample_oci_hook_requires_and_checks_the_prepared_amd64_view(self):
        relative = Path("Samples/Hexalith.Sample")
        module = self.root / relative
        module.mkdir(parents=True)
        shutil.copyfile(ROOT / relative / "verify-prepared-image.py", module / "verify-prepared-image.py")
        action = Path(".github/actions/after-integration-tests")
        shutil.copytree(ROOT / action, self.root / action)
        docker = self.fixture.bin / "docker"
        docker.write_text(f"#!{sys.executable}\n" + r'''
import json, os, pathlib, sys
with pathlib.Path("docker-commands.jsonl").open("a") as stream:
    stream.write(json.dumps(sys.argv[1:]) + "\n")
if sys.argv[1:3] == ["image", "inspect"]:
    print(json.dumps([{"Os": "linux", "Architecture": "amd64", "Config": {"Labels": {
        "org.opencontainers.image.revision": os.environ["FIXTURE_IMAGE_SHA"]}}}]))
''')
        docker.chmod(0o755)
        expected = "1" * 40
        entry = {"image": "sample:0.0.0", "platforms": ["linux/amd64", "linux/arm64"],
                 "dockerAmd64": str(module / "sample.docker-amd64.tar")}
        log = module / "docker-commands.jsonl"
        for enabled, image_sha, status in ((False, expected, 1), (True, expected, 0), (True, "2" * 40, 1)):
            with self.subTest(enabled=enabled, source=image_sha):
                environment = dict(self.environment, GITHUB_SHA=expected, FIXTURE_IMAGE_SHA=image_sha)
                environment.pop("HEXALITH_PREPARED_OCI", None)
                if enabled:
                    environment["HEXALITH_PREPARED_OCI"] = json.dumps({"sample": entry})
                harness = CompositeHarness(self.root, environment)
                result = harness.run_action(self.root / action, {})
                self.assertEqual(status, result.returncode, result.stdout + result.stderr)
                if enabled:
                    self.assertEqual([["load", "--input", entry["dockerAmd64"]],
                                      ["image", "inspect", entry["image"]], ["image", "rm", entry["image"]]],
                                     [json.loads(line) for line in log.read_text().splitlines()])
                    log.unlink()
                else:
                    self.assertFalse(log.exists())


if __name__ == "__main__":
    unittest.main()
