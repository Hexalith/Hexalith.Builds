"""Behavioral coverage for shared CI; no workflow-source assertions."""

from __future__ import annotations

import contextlib
import ctypes
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "Github/lib/ci_pipeline.py"
SPEC = importlib.util.spec_from_file_location("ci_pipeline", SCRIPT)
PIPE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = PIPE
SPEC.loader.exec_module(PIPE)
BUILDS = "Hexalith/Hexalith.Builds"
# Deliberately independent of the implementation's flag factories: removing a
# mandatory property or switch must fail this contract.
EXPECTED_AUDIT = ("-p:NuGetAudit=true", "-p:NuGetAuditMode=all", "-p:NuGetAuditLevel=low")
EXPECTED_PROPERTIES = ("-p:Configuration=Release", "-p:UseHexalithProjectReferences=false", "-p:ShouldUnsetParentConfigurationAndPlatform=false",
                       *EXPECTED_AUDIT, f"-p:RestoreConfigFile={ROOT / 'NuGet.ci.Config'}",
                       "-p:EnableNETAnalyzers=true", "-p:RunAnalyzers=true", "-p:RunAnalyzersDuringBuild=true")
EXPECTED_ENGINE_FLAGS = ("-noAutoResponse", "-warnaserror")
EXPECTED_MTP_FLAGS = ("-p:TreatWarningsAsErrors=true", "-p:MSBuildTreatWarningsAsErrors=true")


def configuration(solution="Fixture.slnx"):
    return {"schema": "hexalith.ci.v1", "npmWorkspaces": [], "dotnetTools": False, "solution": solution, "dapr": False,
            "browsers": False, "registry": False, "ciTimeoutMinutes": 30, "codeql": [],
            "tests": {"integration": [], "exclude": {}, "minimumExpectedTests": {}, "failSkips": False}, "hooks": [], "jobs": {}, "submodules": []}


FAKE_DOTNET = r'''
import json, os, pathlib, sys
root=pathlib.Path.cwd()
data=json.loads((root / "fake-sdk.json").read_text())
args=sys.argv[1:]
with (root / "commands.jsonl").open("a") as log:
    log.write(json.dumps(args)+"\n")
command=args[0]
if data.get("failure")==command:
    print("fake-sdk-stdout-marker")
    print("fake-sdk-stderr-marker", file=sys.stderr)
    sys.exit(17)
if command=="sln":
    if data.get("broken_list"):
        print("unsupported discovery output")
    else:
        print("Project(s)\n----------")
        print("\n".join(project for project in data["projects"] if project not in data.get("outside_solution", [])))
elif command=="msbuild":
    if data.get("broken_metadata"):
        print('{"Properties":{"IsTestProject":"maybe"}}')
    else:
        project=args[1]
        inner=next((arg.split("=",1)[1] for arg in args if arg.startswith("-p:TargetFramework=")), "")
        values={"IsTestProject":str(data["projects"][project]).lower(), "TargetFramework":"net11.0",
                "TargetFrameworks":"", "IsCrossTargetingBuild":"", "XunitTestProject":str(data.get("xunit",True)).lower(),
                "TargetPath":str(root / pathlib.Path(project).parent / "bin/Release/net11.0" / (pathlib.Path(project).stem+".dll"))}
        if data.get("cross") and project.endswith("A.Tests.csproj"):
            values.update(TargetFrameworks=data.get("frameworks", "net11.0;net11.0-windows"), IsCrossTargetingBuild="true")
            if inner:
                values["IsCrossTargetingBuild"]="false"
                values["TargetFramework"]=inner
                values["TargetPath"]=str(root / pathlib.Path(project).parent / "bin/Release" / inner / (pathlib.Path(project).stem+".dll"))
                if data.get("inconsistent") and inner=="net11.0-windows":
                    values["IsTestProject"]="false"
                if data.get("outer_only"):
                    values["IsTestProject"]="false"
            else:
                # Like SDK 10/xunit.v3: package imports apply only to inner builds.
                values["XunitTestProject"]=""
        values.update(data.get("metadata",{}).get(project,{}))
        values.update(data.get("framework_metadata",{}).get(project,{}).get(inner,{}))
        print(json.dumps({"Properties":values}))
elif command=="test":
    project=args[2] if args[1]=="--project" else args[1]
    framework=args[args.index("--framework")+1] if "--framework" in args else ""
    if data.get("hang_project")==project and (not data.get("hang_framework") or data["hang_framework"]==framework):
        import signal, subprocess, time
        worker = r"""
import json, os, pathlib, signal, sys
root = pathlib.Path(sys.argv[1])
if sys.argv[2] == "1":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
signal.alarm(30)
(root / "hung-descendant.json").write_text(json.dumps({"pid": os.getpid(), "group": os.getpgrp()}))
while True:
    signal.pause()
"""
        subprocess.Popen([sys.executable, "-S", "-c", worker, str(root), "1" if data.get("hang_ignore_sigterm") else "0"])
        deadline = time.monotonic() + 5
        while not (root / "hung-descendant.json").exists():
            assert time.monotonic() < deadline, "hung descendant did not start"
            time.sleep(0.01)
        (root / "hung-parent.json").write_text(json.dumps({"pid": os.getpid(), "group": os.getpgrp()}))
        if data.get("hang_ignore_sigterm"):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.alarm(30)
        while True:
            signal.pause()
    if "--results-directory" in args:
        directory=pathlib.Path(args[args.index("--results-directory")+1])
        directory.mkdir(parents=True, exist_ok=True)
        if not data.get("missing_trx") and framework not in data.get("missing_trx_frameworks", []):
            (directory/"results.trx").write_text('<TestRun><Results><UnitTestResult outcome="Passed" /><UnitTestResult outcome="Passed" /></Results><ResultSummary outcome="Completed"><Counters total="2" executed="2" passed="2" failed="0" /></ResultSummary></TestRun>')
        if ("--coverage" in args or "--collect" in args) and not data.get("missing_coverage"):
            coverage='<coverage><packages><package><classes><class filename="src/Product/Target.cs"><lines><line number="1" hits="1" branch="True" condition-coverage="100% (2/2)" /></lines></class></classes></package></packages></coverage>'
            hits=data.get("coverage_hits_by_project", {}).get(project, data.get("coverage_hits", 1))
            (directory/"coverage.cobertura.xml").write_text(coverage.replace('hits="1"', 'hits="'+str(hits)+'"'))
    with (root / "tests-completed").open("a") as results:
        results.write(project+":failing-test-completed\n")
        results.write(project+":passing-test-completed\n")
    if "--minimum-expected-tests" in args and data.get("test_count", 2)<int(args[args.index("--minimum-expected-tests")+1]):
        sys.exit(24)
    if "--fail-skips" in args and data.get("skipped", False):
        sys.exit(25)
    if data.get("fail_project")==project and (not data.get("fail_framework") or data["fail_framework"]==framework):
        sys.exit(23)
elif command=="build":
    (root / "build-completed").write_text("Release")
'''


class SubprocessPipelineTests(unittest.TestCase):
    def test_private_preparation_preserves_environment_without_omitting_build(self):
        self.assertTrue(PIPE.preparation_environment("setup"))
        self.assertFalse(PIPE.preparation_environment("preserve"))
        for mode in ("", "skip", "false", "${{ inputs.mode }}"):
            with self.subTest(mode=mode), self.assertRaises(PIPE.PipelineError):
                PIPE.preparation_environment(mode)

    def test_private_request_requires_digest_and_green_same_source(self):
        PIPE.validate_qualification_request("a" * 64, "b" * 40, "b" * 40)
        for digest, ci_source, source in (("", "b" * 40, "b" * 40), ("A" * 64, "b" * 40, "b" * 40),
                                          ("a" * 64, "c" * 40, "b" * 40), ("a" * 64, "", "")):
            with self.subTest(digest=digest, source=source), self.assertRaises(PIPE.PipelineError):
                PIPE.validate_qualification_request(digest, ci_source, source)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ci-pipeline-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.document = configuration()
        self.data = {"projects": {"test/Z.Tests/Z.Tests.csproj": True,
                                  "src/Ordinary.csproj": False,
                                  "test/A space/A.Tests.csproj": True,
                                  "test/Fixture.IntegrationTests.csproj": True}}
        self.bin = self.root / "sdk"
        self.bin.mkdir()
        fake = self.bin / "dotnet"
        fake.write_text(f"#!{sys.executable}\n" + FAKE_DOTNET, encoding="utf-8")
        fake.chmod(0o755)
        for project in self.data["projects"]:
            path = self.root / project
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("<Project />", encoding="utf-8")
        (self.root / "src/Product").mkdir()
        (self.root / "src/Product/Target.cs").write_text("// product coverage fixture")
        (self.root / "Fixture.slnx").write_text("<Solution />", encoding="utf-8")
        (self.root / "global.json").write_text(json.dumps({"sdk": {"version": "11.0.100", "rollForward": "latestPatch"},
                                                           "test": {"runner": "Microsoft.Testing.Platform"}}))
        (self.root / ".github").mkdir()
        self.environment = os.environ.copy()
        self.environment["PATH"] = str(self.bin) + os.pathsep + self.environment.get("PATH", "")
        self.environment.pop("GITHUB_OUTPUT", None)
        self.environment.pop("CI_MODULE_ROOT", None)
        self.environment.pop("CI_EXPECTED_SOURCE", None)
        self.environment.pop(PIPE.TEST_PROJECT_TIMEOUT_ENV, None)
        self.environment.pop("CI_JOB_TIMEOUT_MINUTES", None)
        self.environment.pop("CI_JOB_STARTED_EPOCH", None)

    def invoke(self, *arguments, isolation="-I"):
        (self.root / ".github/hexalith-ci.json").write_text(json.dumps(self.document))
        (self.root / "fake-sdk.json").write_text(json.dumps(self.data))
        return subprocess.run([sys.executable, isolation, "-S", str(SCRIPT), "--workspace", str(self.root),
                               "--repository", BUILDS, *arguments], env=self.environment,
                              text=True, capture_output=True, check=False)

    def commands(self):
        path = self.root / "commands.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_one_restore_release_package_flags_classification_and_order(self):
        result = self.invoke()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        commands = self.commands()
        self.assertEqual(["restore", "build"], [command[0] for command in commands[:2]])
        self.assertEqual(1, sum(command[0] == "restore" for command in commands))
        tests = [command for command in commands if command[0] == "test"]
        self.assertEqual(["test/A space/A.Tests.csproj", "test/Z.Tests/Z.Tests.csproj"],
                         [command[2] for command in tests])
        for command in commands:
            if command[0] == "sln":
                continue
            extra = EXPECTED_MTP_FLAGS if command[0] == "test" else EXPECTED_ENGINE_FLAGS
            for flag in (*EXPECTED_PROPERTIES, *extra):
                self.assertIn(flag, command)
            self.assertNotIn("--fail-fast", command)
        for command in tests:
            self.assertIn("--no-build", command)
            self.assertIn("--no-restore", command)
            self.assertNotIn("-noAutoResponse", command)
            self.assertNotIn("-warnaserror", command)
            self.assertEqual(["--stop-on-fail", "off"], command[-2:])
        self.assertIn("--no-restore", commands[1])
        self.assertIn('"integration": ["test/Fixture.IntegrationTests.csproj"]', result.stdout)

    def test_audit_policy_is_identical_with_and_without_native_reuse(self):
        for reuse in (False, True):
            with self.subTest(reuse=reuse):
                self.document.update(nativeBuildReuse=reuse, moduleManifest="module.json" if reuse else None)
                prepared = PIPE.PreparedConfig(self.root, self.root, self.document, "Fixture.slnx", "global.json", ())
                with mock.patch.dict(os.environ, self.environment):
                    (self.root / "fake-sdk.json").write_text(json.dumps(self.data))
                    PIPE.restore_and_build(prepared)
                    PIPE.run_unit_tests(prepared, repository=BUILDS)
                commands = self.commands()
                (self.root / "commands.jsonl").unlink()
                self.assertEqual(reuse, "--force-evaluate" in commands[0])
                self.assertEqual({"restore", "build", "sln", "msbuild", "test"}, {c[0] for c in commands})
                for command in commands:
                    if command[0] != "sln":
                        audit = [arg for arg in command if arg.lower().startswith("-p:nugetaudit")]
                        self.assertCountEqual(EXPECTED_AUDIT, audit)

    def test_native_reuse_audits_stage_two_and_seals_original_declared_output(self):
        manifest = self.root / "module.json"
        project = "test/Fixture.IntegrationTests.csproj"
        self.document.update(moduleManifest=manifest.name, nativeBuildReuse=True)
        PIPE.validate_config(self.document, repository=BUILDS)
        manifest.write_text(json.dumps({"schema": "hexalith.module-manifest.v2", "modules": [{"tests": [
            {"name": "package", "mode": "package", "executor": "mtp", "entry": project},
            {"name": "source", "mode": "source", "executor": "mtp", "entry": project},
        ]}]}), encoding="utf-8")
        prepared = PIPE.PreparedConfig(self.root, self.root, self.document, "Fixture.slnx", "global.json", ())
        entry = self.root / "test/bin/Release/net11.0/Fixture.IntegrationTests.dll"
        assets = self.root / "test/obj/project.assets.json"
        git_environment = self.root / "github-env"
        calls = []
        digest = "a" * 64

        def run(arguments, root, *, capture=False):
            self.assertEqual(self.root, root)
            calls.append(arguments[1])
            if not capture:
                self.assertIn("-p:NuGetAudit=true", arguments)
                self.assertIn("-p:NuGetAuditMode=all", arguments)
                self.assertIn("-p:NuGetAuditLevel=low", arguments)
                self.assertNotIn("-p:NuGetAudit=false", arguments)
                self.assertIn("--force-evaluate" if arguments[1] == "restore" else "--no-restore", arguments)
                return ""
            self.assertIn("prepare-native-build", arguments)
            inputs = Path(arguments[arguments.index("--build-inputs") + 1])
            self.assertEqual([{"role": "test.package", "entry": str(entry), "assets": str(assets),
                               "project": str(self.root / project)}], json.loads(inputs.read_text()))
            payload = Path(arguments[arguments.index("--workspace") + 1])
            payload.mkdir()
            (payload / "receipt.json").write_text("fixture receipt", encoding="utf-8")
            return json.dumps({"status": "prepared", "nativeBuildReceiptSha256": digest})

        properties = {"TargetFramework": "net11.0", "TargetFrameworks": "", "TargetPath": str(entry),
                      "ProjectAssetsFile": str(assets)}
        with (mock.patch.dict(os.environ, {"RUNNER_TEMP": str(self.root), "GITHUB_ENV": str(git_environment)}),
              mock.patch.object(PIPE, "solution_projects", return_value=(project,)),
              mock.patch.object(PIPE, "evaluated_properties", return_value=properties),
              mock.patch.object(PIPE, "run_command", side_effect=run),
              mock.patch.object(PIPE, "publish_outputs") as publish):
            PIPE.restore_and_build(prepared, publish_native_build=True)
            PIPE.restore_and_build(prepared)
        self.assertEqual(["restore", "build", "tool", "restore", "build"], calls)
        receipt = publish.call_args.args[0]["prepared-native-build"]
        self.assertEqual([f"CI_PREPARED_NATIVE_BUILD={receipt}", f"CI_PREPARED_NATIVE_BUILD_SHA256={digest}"],
                         git_environment.read_text().splitlines())
        self.assertFalse((Path(receipt).parent.parent / "inputs.json").exists())

    def test_native_reuse_requires_a_boolean_and_a_module_manifest(self):
        for options, error in (({"nativeBuildReuse": "true"}, "expected a boolean"),
                               ({"nativeBuildReuse": True}, "requires a v2 moduleManifest")):
            with self.subTest(options=options), self.assertRaisesRegex(PIPE.ConfigError, error):
                PIPE.validate_config({**self.document, **options}, repository=BUILDS)

    def test_runner_owned_project_replaces_only_its_direct_test_and_preserves_ordinal_order(self):
        project = "test/Fixture.IntegrationTests.csproj"
        before, after = "test/A.IntegrationTests.csproj", "test/Z.IntegrationTests.csproj"
        for path in (before, after):
            (self.root / path).write_text("<Project />")
        self.document.update(moduleManifest="module.json", nativeBuildReuse=True)
        self.document["tests"].update(minimumExpectedTests={project: 2}, failSkips=True)
        declarations = [
            {"name": "durable", "mode": "source", "executor": "mtp", "entry": project},
            {"name": "durable-package", "mode": "package", "executor": "mtp", "entry": project},
        ]
        manifest = self.root / "module.json"
        manifest.write_text(json.dumps({"schema": "hexalith.module-manifest.v2", "modules": [{"tests": declarations}]}))
        prepared = PIPE.PreparedConfig(self.root, self.root, self.document, "Fixture.slnx", "global.json", ())
        classified = PIPE.TestProjects((), (before, project, after), ())
        expected = PIPE.stage_state(prepared, classified)
        calls = []

        def direct(root, projects, **options):
            self.assertEqual(root, self.root)
            self.assertTrue(options["fail_skips"])
            calls.extend(projects)

        def owned(config, path, profile):
            self.assertIs(config, prepared)
            calls.append((path, profile))

        with (mock.patch.object(PIPE, "classified_projects", return_value=classified),
              mock.patch.object(PIPE, "execute_test_projects", side_effect=direct),
              mock.patch.object(PIPE, "execute_runner_owned_project", side_effect=owned) as execute):
            with self.assertRaisesRegex(PIPE.PipelineError, "successful unit stage state"):
                PIPE.run_integration_tests(prepared, repository=BUILDS)
            self.assertEqual([], calls)
            PIPE.run_integration_tests(prepared, repository=BUILDS, expected_state=expected)
            self.assertEqual([before, (project, "durable-package"), after], calls)
            execute.side_effect = PIPE.PipelineError("missing owner evidence")
            calls.clear()
            with self.assertRaisesRegex(PIPE.PipelineError, "missing owner evidence"):
                PIPE.run_integration_tests(prepared, repository=BUILDS, expected_state=expected)
            self.assertEqual([before], calls)
            manifest.write_text(json.dumps({"schema": "hexalith.module-manifest.v2",
                                           "modules": [{"tests": declarations[:1]}]}))
            calls.clear()
            with self.assertRaisesRegex(PIPE.PipelineError, "one native package profile"):
                PIPE.run_integration_tests(prepared, repository=BUILDS, expected_state=expected)
            self.assertEqual([], calls)

    def test_runner_owned_project_checks_classification_and_report_support(self):
        project = "test/Fixture.IntegrationTests.csproj"
        self.document.update(moduleManifest="module.json", nativeBuildReuse=True)
        (self.root / "module.json").write_text(json.dumps({"schema": "hexalith.module-manifest.v2", "modules": [{
            "tests": [{"name": "package", "mode": "package", "executor": "mtp", "entry": project}]
        }]}))
        prepared = PIPE.PreparedConfig(self.root, self.root, self.document, "Fixture.slnx", "global.json", ())
        with self.assertRaisesRegex(PIPE.PipelineError, "classified integration project"):
            PIPE.runner_owned_project(prepared, PIPE.TestProjects((project,), (), ()))
        self.document["tests"]["reports"] = {}
        with self.assertRaisesRegex(PIPE.PipelineError, "report aggregation"):
            PIPE.runner_owned_project(prepared, PIPE.TestProjects((), (project,), ()))

    def test_runner_owned_project_passes_the_configured_test_floor_and_bounded_budget(self):
        project = "test/Fixture.IntegrationTests.csproj"
        self.document.update(moduleManifest="module.json", nativeBuildReuse=True)
        self.document["tests"]["minimumExpectedTests"] = {project: 2}
        prepared = PIPE.PreparedConfig(self.root, self.root, self.document, "Fixture.slnx", "global.json", ())
        helper = mock.Mock(DEFAULT_STEP_TIMEOUT_MINUTES=40)
        helper.job_root.return_value = self.root / "temp"
        helper.derived_timeout.return_value = 800
        helper.run_integration.return_value = 0
        with (mock.patch.dict(os.environ, {"CI_JOB_TIMEOUT_MINUTES": "45", "CI_JOB_STARTED_EPOCH": "123"}),
              mock.patch.object(PIPE, "integration_owner_helper", return_value=helper)):
            PIPE.execute_runner_owned_project(prepared, project, "package")
        helper.derived_timeout.assert_called_once_with(40, 45, 123)
        helper.run_integration.assert_called_once_with(self.root, "module.json", ["package"],
            self.root / "temp/hexalith-ci-owner.json", self.root / "TestResults/shared-ci/runner-owned", 800,
            prepared_native_build=True, minimum_tests=2)

    def test_multi_profile_with_attached_plans_runs_slots_and_fail_fast(self):
        platform_proj = "test/Module.Platform.IntegrationTests.csproj"
        lifecycle_proj = "test/Module.Lifecycle.IntegrationTests.csproj"
        attached_proj = "test/Module.Attached.IntegrationTests.csproj"
        direct_before = "test/A.Direct.IntegrationTests.csproj"
        direct_after = "test/Z.Direct.IntegrationTests.csproj"
        for path in (direct_before, attached_proj, lifecycle_proj, platform_proj, direct_after):
            (self.root / path).write_text("<Project />")
        self.document.update(
            moduleManifest="module.json",
            nativeBuildReuse=True,
            nativeAttachedProfiles={"attached-lifecycle-package": "lifecycle-package"},
        )
        self.document["tests"].update(
            minimumExpectedTests={platform_proj: 5, lifecycle_proj: 3, attached_proj: 2},
            failSkips=True,
        )
        declarations = [
            {"name": "platform-source", "mode": "source", "executor": "mtp", "entry": platform_proj},
            {"name": "platform-package", "mode": "package", "executor": "mtp", "entry": platform_proj},
            {"name": "lifecycle-source", "mode": "source", "executor": "mtp", "entry": lifecycle_proj},
            {"name": "lifecycle-package", "mode": "package", "executor": "mtp", "entry": lifecycle_proj},
            {"name": "attached-lifecycle-source", "mode": "source", "executor": "mtp", "entry": attached_proj},
            {"name": "attached-lifecycle-package", "mode": "package", "executor": "mtp", "entry": attached_proj},
        ]
        manifest = self.root / "module.json"
        manifest.write_text(json.dumps({"schema": "hexalith.module-manifest.v2", "modules": [{"tests": declarations}]}))
        prepared = PIPE.PreparedConfig(self.root, self.root, self.document, "Fixture.slnx", "global.json", ())
        classified = PIPE.TestProjects(
            (),
            tuple(sorted((direct_before, attached_proj, lifecycle_proj, platform_proj, direct_after))),
            (),
        )
        expected = PIPE.stage_state(prepared, classified)
        events = []

        def direct(root, projects, **options):
            events.append(("direct", projects))

        def run_helper(root, manifest_rel, profiles, receipt, evidence, timeout, *,
                       prepared_native_build=False, minimum_tests=1,
                       attached_profiles=None, attached_minimum_tests=None, attached_evidence=None):
            events.append((
                "owner",
                profiles,
                receipt.relative_to(self.root / "temp").as_posix(),
                evidence.relative_to(self.root).as_posix(),
                prepared_native_build,
                minimum_tests,
                attached_profiles,
                attached_minimum_tests,
                {k: v.relative_to(self.root).as_posix() for k, v in (attached_evidence or {}).items()},
            ))
            return 0

        helper = mock.Mock(DEFAULT_STEP_TIMEOUT_MINUTES=40)
        helper.job_root.return_value = self.root / "temp"
        helper.owner_slot_receipt.side_effect = lambda temp, prof: temp / "hexalith-ci-owners" / prof / "hexalith-ci-owner.json"
        helper.derived_timeout.return_value = 900
        helper.run_integration.side_effect = run_helper
        with (mock.patch.dict(os.environ, {"CI_JOB_TIMEOUT_MINUTES": "45", "CI_JOB_STARTED_EPOCH": "123"}),
              mock.patch.object(PIPE, "classified_projects", return_value=classified),
              mock.patch.object(PIPE, "execute_test_projects", side_effect=direct),
              mock.patch.object(PIPE, "integration_owner_helper", return_value=helper)):
            PIPE.run_integration_tests(prepared, repository=BUILDS, expected_state=expected)
        self.assertEqual([
            ("direct", (direct_before,)),
            ("owner", ["lifecycle-package"], "hexalith-ci-owners/lifecycle-package/hexalith-ci-owner.json",
             "TestResults/shared-ci/runner-owned/lifecycle-package", True, 3,
             ["attached-lifecycle-package"], {"attached-lifecycle-package": 2},
             {"attached-lifecycle-package": "TestResults/shared-ci/runner-owned/attached-lifecycle-package"}),
            ("owner", ["platform-package"], "hexalith-ci-owners/platform-package/hexalith-ci-owner.json",
             "TestResults/shared-ci/runner-owned/platform-package", True, 5,
             None, None, {}),
            ("direct", (direct_after,)),
        ], events)
        # Fail-fast: when the first standalone owner fails, later standalone owners and direct projects never start.
        events.clear()
        helper.run_integration.side_effect = lambda *args, **kwargs: (events.append(("owner", args[2])), 1)[1]
        with (mock.patch.dict(os.environ, {"CI_JOB_TIMEOUT_MINUTES": "45", "CI_JOB_STARTED_EPOCH": "123"}),
              mock.patch.object(PIPE, "classified_projects", return_value=classified),
              mock.patch.object(PIPE, "execute_test_projects", side_effect=direct),
              mock.patch.object(PIPE, "integration_owner_helper", return_value=helper)):
            with self.assertRaises(PIPE.PipelineError):
                PIPE.run_integration_tests(prepared, repository=BUILDS, expected_state=expected)
        self.assertEqual([("direct", (direct_before,)), ("owner", ["lifecycle-package"])], events)

    def test_multi_profile_refuses_unpaired_source_and_invalid_attachment_bindings(self):
        p1 = "test/First.IntegrationTests.csproj"
        p2 = "test/Second.IntegrationTests.csproj"
        self.document.update(moduleManifest="module.json", nativeBuildReuse=True)
        classified = PIPE.TestProjects((), (p1, p2), ())
        manifest = self.root / "module.json"
        # Unpaired source project p2 alongside package p1.
        manifest.write_text(json.dumps({"schema": "hexalith.module-manifest.v2", "modules": [{"tests": [
            {"name": "first-package", "mode": "package", "executor": "mtp", "entry": p1},
            {"name": "second-source", "mode": "source", "executor": "mtp", "entry": p2},
        ]}]}))
        prepared = PIPE.PreparedConfig(self.root, self.root, self.document, "Fixture.slnx", "global.json", ())
        with self.assertRaisesRegex(PIPE.PipelineError, "no unpaired source projects"):
            PIPE.runner_owned_project(prepared, classified)
        # Unknown owner/attached profile in nativeAttachedProfiles.
        manifest.write_text(json.dumps({"schema": "hexalith.module-manifest.v2", "modules": [{"tests": [
            {"name": "first-package", "mode": "package", "executor": "mtp", "entry": p1},
            {"name": "second-package", "mode": "package", "executor": "mtp", "entry": p2},
        ]}]}))
        for bad_map, pattern in (
            ({"unknown-att": "first-package"}, "declared native package profiles"),
            ({"second-package": "unknown-owner"}, "declared native package profiles"),
            ({"first-package": "first-package"}, "cannot target itself"),
            ({"second-package": "first-package", "first-package": "second-package"}, "chain/cycle"),
        ):
            with self.subTest(bad_map=bad_map):
                bad_doc = dict(self.document, nativeAttachedProfiles=bad_map)
                bad_prepared = PIPE.PreparedConfig(self.root, self.root, bad_doc, "Fixture.slnx", "global.json", ())
                with self.assertRaisesRegex(PIPE.PipelineError, pattern):
                    PIPE.runner_owned_project(bad_prepared, classified)
        # Non-string / unhashable test entry must raise PipelineError, never uncaught TypeError.
        manifest.write_text(json.dumps({"schema": "hexalith.module-manifest.v2", "modules": [{"tests": [
            {"name": "first-package", "mode": "package", "executor": "mtp", "entry": ["unhashable"]},
        ]}]}))
        with self.assertRaisesRegex(PIPE.PipelineError, "well-formed native test declarations"):
            PIPE.runner_owned_project(prepared, classified)

    def test_seal_native_build_refuses_undeclared_or_source_only_attached_profiles_before_tool(self):
        owner_project = "test/Owner.IntegrationTests.csproj"
        source_project = "test/Source.IntegrationTests.csproj"
        for path in (owner_project, source_project):
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("<Project />")
        manifest = self.root / "module.json"
        manifest.write_text(json.dumps({"schema": "hexalith.module-manifest.v2", "modules": [{"tests": [
            {"name": "owner-package", "mode": "package", "executor": "mtp", "entry": owner_project},
            {"name": "source-only", "mode": "source", "executor": "mtp", "entry": source_project},
        ]}]}))
        props = {
            "TargetFramework": "net11.0",
            "TargetFrameworks": "",
            "TargetPath": str(self.root / "bin/Release/net11.0/Owner.IntegrationTests.dll"),
            "ProjectAssetsFile": str(self.root / "obj/project.assets.json"),
        }
        for bad_map in (
            {"undeclared-profile": "owner-package"},
            {"source-only": "owner-package"},
            {"owner-package": "source-only"},
        ):
            with self.subTest(bad_map=bad_map):
                document = dict(self.document, moduleManifest="module.json", nativeBuildReuse=True,
                                nativeAttachedProfiles=bad_map)
                prepared = PIPE.PreparedConfig(self.root, self.root, document, "Fixture.slnx", "global.json", ())
                with (mock.patch.dict(os.environ, {"RUNNER_TEMP": str(self.root)}),
                      mock.patch.object(PIPE, "evaluated_properties", return_value=props),
                      mock.patch.object(PIPE, "run_command") as run_mock):
                    with self.assertRaisesRegex(PIPE.PipelineError, "declared native package profiles"):
                        PIPE.seal_native_build(prepared, {owner_project, source_project}, ["-c", "Release"])
                run_mock.assert_not_called()

    def test_run_integration_tests_does_not_flush_direct_batch_on_attached_only_project(self):
        direct_a = "test/A.Direct.IntegrationTests.csproj"
        attached_proj = "test/B.AttachedOnly.IntegrationTests.csproj"
        direct_b = "test/C.Direct.IntegrationTests.csproj"
        owner_proj = "test/D.Owner.IntegrationTests.csproj"
        self.document.update(
            moduleManifest="module.json",
            nativeBuildReuse=True,
            nativeAttachedProfiles={"attached-package": "owner-package"},
        )
        (self.root / "module.json").write_text(json.dumps({"schema": "hexalith.module-manifest.v2", "modules": [{"tests": [
            {"name": "owner-package", "mode": "package", "executor": "mtp", "entry": owner_proj},
            {"name": "attached-package", "mode": "package", "executor": "mtp", "entry": attached_proj},
        ]}]}))
        prepared = PIPE.PreparedConfig(self.root, self.root, self.document, "Fixture.slnx", "global.json", ())
        classified = PIPE.TestProjects((), (direct_a, attached_proj, direct_b, owner_proj), ())
        expected = PIPE.stage_state(prepared, classified)
        events = []
        helper = mock.Mock()
        helper.job_root.return_value = self.root / "temp"
        helper.owner_slot_receipt.side_effect = lambda temp, prof: temp / "hexalith-ci-owners" / prof / "hexalith-ci-owner.json"
        helper.derived_timeout.return_value = 900
        helper.DEFAULT_STEP_TIMEOUT_MINUTES = 40
        helper.run_integration.side_effect = lambda *args, **kwargs: (events.append(("owner", args[2], kwargs.get("attached_profiles"))), 0)[1]
        with (mock.patch.dict(os.environ, {"CI_JOB_TIMEOUT_MINUTES": "45", "CI_JOB_STARTED_EPOCH": "123"}),
              mock.patch.object(PIPE, "classified_projects", return_value=classified),
              mock.patch.object(PIPE, "execute_test_projects", side_effect=lambda root, projects, **kw: events.append(("direct", projects))),
              mock.patch.object(PIPE, "integration_owner_helper", return_value=helper)):
            PIPE.run_integration_tests(prepared, repository=BUILDS, expected_state=expected)
        self.assertEqual([
            ("direct", (direct_a, direct_b)),
            ("owner", ["owner-package"], ["attached-package"]),
        ], events)

    def test_finalize_integration_owner_delegates_to_finalize_all(self):
        helper = mock.Mock()
        helper.job_root.return_value = self.root / "temp"
        helper.finalize_all.return_value = 0
        with (mock.patch.dict(os.environ, {"CI_JOB_STATUS": "cancelled"}),
              mock.patch.object(PIPE, "integration_owner_helper", return_value=helper)):
            PIPE.finalize_integration_owner(self.root, BUILDS, "")
        helper.finalize_all.assert_called_once_with(
            self.root.resolve(),
            self.root.resolve() / "TestResults/shared-ci/runner-owned",
            job_status="cancelled",
        )
        helper.finalize_all.return_value = 1
        with (mock.patch.dict(os.environ, {"CI_JOB_STATUS": "failure"}),
              mock.patch.object(PIPE, "integration_owner_helper", return_value=helper)):
            with self.assertRaisesRegex(PIPE.PipelineError, "cleanup failed"):
                PIPE.finalize_integration_owner(self.root, BUILDS, "")

    def test_leading_dash_solution_is_passed_as_an_absolute_path(self):
        self.document["solution"] = "-consumer solution.slnx"
        solution = self.root / self.document["solution"]
        (self.root / "Fixture.slnx").rename(solution)
        result = self.invoke()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual([["restore", str(solution)], ["build", str(solution)]],
                         [call[:2] for call in self.commands() if call[0] in {"restore", "build"}])

    def test_failure_completes_the_project_and_preserves_status_without_starting_later_project(self):
        self.data["fail_project"] = "test/A space/A.Tests.csproj"
        result = self.invoke()
        self.assertEqual(23, result.returncode, result.stdout + result.stderr)
        completed = (self.root / "tests-completed").read_text().splitlines()
        self.assertEqual(["test/A space/A.Tests.csproj:failing-test-completed",
                          "test/A space/A.Tests.csproj:passing-test-completed"], completed)
        self.assertEqual(1, sum(command[0] == "test" for command in self.commands()))

    def test_hung_test_project_times_out_reaps_process_tree_and_stops_successor(self):
        self.assertEqual(PIPE.DEFAULT_TEST_PROJECT_TIMEOUT_SECONDS, 900.0)
        hung_project = "test/A space/A.Tests.csproj"
        self.data["hang_project"] = hung_project
        for runner in ("Microsoft.Testing.Platform", "VSTest"):
            with self.subTest(runner=runner):
                for artifact in ("commands.jsonl", "hung-parent.json", "hung-descendant.json", "tests-completed"):
                    (self.root / artifact).unlink(missing_ok=True)
                (self.root / "global.json").write_text(json.dumps({
                    "sdk": {"version": "11.0.100", "rollForward": "latestPatch"},
                    "test": {"runner": runner},
                }))
                env = self.environment.copy()
                env[PIPE.TEST_PROJECT_TIMEOUT_ENV] = "0.4"
                original_env = self.environment
                self.environment = env
                started = time.monotonic()
                try:
                    result = self.invoke("--phase", "unit")
                finally:
                    self.environment = original_env
                elapsed = time.monotonic() - started
                self.assertEqual(1, result.returncode, result.stdout + result.stderr)
                self.assertLess(elapsed, 10.0)
                self.assertIn("Unit tests timed out", result.stderr)
                self.assertIn(hung_project, result.stderr)
                parent = json.loads((self.root / "hung-parent.json").read_text())
                descendant = json.loads((self.root / "hung-descendant.json").read_text())
                self.assertEqual(descendant["group"], parent["pid"])
                with self.assertRaises(ProcessLookupError):
                    os.kill(parent["pid"], 0)
                with self.assertRaises(ProcessLookupError):
                    os.kill(descendant["pid"], 0)
                tests = [command for command in self.commands() if command[0] == "test"]
                self.assertEqual(1, len(tests))
                self.assertNotIn("--hangdump", tests[0])
                if runner == "Microsoft.Testing.Platform":
                    self.assertEqual(hung_project, tests[0][2])
                    self.assertNotIn("-noAutoResponse", tests[0])
                    self.assertNotIn("-warnaserror", tests[0])
                    self.assertEqual(["--stop-on-fail", "off"], tests[0][-2:])
                else:
                    self.assertEqual(hung_project, tests[0][1])
                    self.assertNotIn("--project", tests[0])
                    self.assertEqual(["--", "xUnit.StopOnFail=false"], tests[0][-2:])

    def test_run_command_timeout_escalates_to_sigkill_and_reaps_stubborn_descendant(self):
        script = r"""
import json, os, pathlib, signal, subprocess, sys, time
root = pathlib.Path(sys.argv[1])
worker = r'''
import json, os, pathlib, signal, sys
root = pathlib.Path(sys.argv[1])
signal.signal(signal.SIGTERM, signal.SIG_IGN)
signal.alarm(30)
(root / "stubborn-descendant.json").write_text(json.dumps({"pid": os.getpid(), "group": os.getpgrp()}))
while True:
    signal.pause()
'''
subprocess.Popen([sys.executable, "-S", "-c", worker, str(root)])
deadline = time.monotonic() + 5
while not (root / "stubborn-descendant.json").exists():
    assert time.monotonic() < deadline
    time.sleep(0.01)
(root / "stubborn-parent.json").write_text(json.dumps({"pid": os.getpid(), "group": os.getpgrp()}))
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print("partial-stdout-before-hang", flush=True)
print("partial-stderr-before-hang", file=sys.stderr, flush=True)
signal.alarm(30)
while True:
    signal.pause()
"""
        stderr = io.StringIO()
        previous = ctypes.c_int()
        libc = ctypes.CDLL(None, use_errno=True) if sys.platform.startswith("linux") else None
        if libc is not None:
            self.assertEqual(0, libc.prctl(37, ctypes.byref(previous), 0, 0, 0))
        with contextlib.redirect_stderr(stderr), self.assertRaises(PIPE.PipelineError) as raised:
            PIPE.run_command([sys.executable, "-S", "-c", script, str(self.root)], self.root, capture=True, timeout=0.3)
        self.assertIsInstance(raised.exception, PIPE.CommandTimeoutError)
        self.assertRegex(str(raised.exception), r"timed out after 0\.3s")
        self.assertIn("partial-stdout-before-hang", stderr.getvalue())
        self.assertIn("partial-stderr-before-hang", stderr.getvalue())
        parent = json.loads((self.root / "stubborn-parent.json").read_text())
        descendant = json.loads((self.root / "stubborn-descendant.json").read_text())
        self.assertEqual(descendant["group"], parent["pid"])
        with self.assertRaises(ProcessLookupError):
            os.kill(parent["pid"], 0)
        with self.assertRaises(ProcessLookupError):
            os.kill(descendant["pid"], 0)
        if libc is not None:
            after = ctypes.c_int()
            self.assertEqual(0, libc.prctl(37, ctypes.byref(after), 0, 0, 0))
            self.assertEqual(previous.value, after.value)

    def test_run_command_reaps_adopted_zombies_while_the_command_is_running(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("adopted-zombie reaping is Linux-specific")
        script = r"""
import os, pathlib, sys, time
root = pathlib.Path(sys.argv[1])
intermediate = os.fork()
if intermediate == 0:
    grandchild = os.fork()
    if grandchild == 0:
        (root / "orphan.pid").write_text(str(os.getpid()))
        time.sleep(120)
        os._exit(0)
    os._exit(0)
os.waitpid(intermediate, 0)
deadline = time.monotonic() + 10
while not (root / "release").exists():
    if time.monotonic() >= deadline:
        os._exit(2)
    time.sleep(0.05)
os._exit(0)
"""
        failures: list[BaseException] = []

        def invoke() -> None:
            try:
                PIPE.run_command([sys.executable, "-S", "-c", script, str(self.root)], self.root, timeout=20)
            except BaseException as error:
                failures.append(error)

        worker = threading.Thread(target=invoke)
        orphan = 0
        worker.start()
        try:
            pid_path = self.root / "orphan.pid"
            appeared = time.monotonic() + 5
            while not pid_path.exists():
                self.assertTrue(worker.is_alive())
                self.assertLess(time.monotonic(), appeared)
                time.sleep(0.02)
            orphan = int(pid_path.read_text())
            os.kill(orphan, signal.SIGKILL)
            disappeared = time.monotonic() + 3
            while os.path.exists(f"/proc/{orphan}") and time.monotonic() < disappeared:
                time.sleep(0.05)
            self.assertFalse(os.path.exists(f"/proc/{orphan}"), "adopted zombie remained visible while the command ran")
        finally:
            (self.root / "release").write_text("1")
            worker.join(10)
            if orphan and os.path.exists(f"/proc/{orphan}"):
                try:
                    os.kill(orphan, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    os.waitpid(orphan, os.WNOHANG)
                except ChildProcessError:
                    pass
        self.assertFalse(worker.is_alive())
        self.assertEqual([], failures)

    def test_timeout_clamps_to_remaining_job_budget_and_fails_closed_when_exhausted(self):
        hung_project = "test/A space/A.Tests.csproj"
        # 1. Remaining job budget (after teardown reserve) from CI_JOB_TIMEOUT_MINUTES + CI_JOB_STARTED_EPOCH clamps a larger per-project cap.
        self.data["hang_project"] = hung_project
        env = self.environment.copy()
        env[PIPE.TEST_PROJECT_TIMEOUT_ENV] = "30"
        env["CI_JOB_TIMEOUT_MINUTES"] = "1"
        env["CI_JOB_STARTED_EPOCH"] = str(time.time() - 56.5)
        original_env = self.environment
        self.environment = env
        started = time.monotonic()
        try:
            result = self.invoke("--phase", "unit")
        finally:
            self.environment = original_env
        elapsed = time.monotonic() - started
        self.assertEqual(1, result.returncode, result.stdout + result.stderr)
        self.assertLess(elapsed, 5.0)
        self.assertIn("Unit tests timed out", result.stderr)
        self.assertIn(hung_project, result.stderr)
        parent = json.loads((self.root / "hung-parent.json").read_text())
        descendant = json.loads((self.root / "hung-descendant.json").read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(parent["pid"], 0)
        with self.assertRaises(ProcessLookupError):
            os.kill(descendant["pid"], 0)

        # 2. Exhausted usable job budget (including inside the 5% teardown reserve) fails closed without launching dotnet test.
        self.data.pop("hang_project", None)
        for elapsed_seconds in (58.0, 120.0):
            with self.subTest(elapsed_seconds=elapsed_seconds):
                (self.root / "commands.jsonl").unlink(missing_ok=True)
                env = self.environment.copy()
                env[PIPE.TEST_PROJECT_TIMEOUT_ENV] = "30"
                env["CI_JOB_TIMEOUT_MINUTES"] = "1"
                env["CI_JOB_STARTED_EPOCH"] = str(time.time() - elapsed_seconds)
                self.environment = env
                try:
                    result = self.invoke("--phase", "unit")
                finally:
                    self.environment = original_env
                self.assertEqual(1, result.returncode, result.stdout + result.stderr)
                self.assertIn("exceeded remaining job timeout budget", result.stderr)
                self.assertIn(hung_project, result.stderr)
                self.assertFalse(any(command[0] == "test" for command in self.commands()))

        # 3. Document ciTimeoutMinutes reserves teardown margin (min(120s, 5%)) and shrinks across later projects.
        recorded_timeouts: list[tuple[str, float]] = []
        self.document["ciTimeoutMinutes"] = 1
        prepared = PIPE.PreparedConfig(self.root, self.root, self.document, "Fixture.slnx", "global.json", ())
        classified = PIPE.TestProjects(("test/A space/A.Tests.csproj", "test/Z.Tests/Z.Tests.csproj"), (), ())
        props = {"IsTestProject": "true", "TargetFramework": "net11.0", "TargetFrameworks": "",
                 "IsCrossTargetingBuild": "", "XunitTestProject": "true",
                 "TargetPath": str(self.root / "bin/Release/net11.0/Test.dll")}
        clock = [1000.0]

        def fake_run(arguments, root, *, capture=False, timeout=None):
            recorded_timeouts.append((arguments[3], timeout))
            clock[0] += 25.0
            return ""

        with (mock.patch.dict(os.environ, {}, clear=False),
              mock.patch.object(PIPE, "classified_projects", return_value=classified),
              mock.patch.object(PIPE, "evaluated_properties", return_value=props),
              mock.patch.object(PIPE, "run_command", side_effect=fake_run),
              mock.patch.object(PIPE.time, "monotonic", side_effect=lambda: clock[0])):
            os.environ.pop("CI_JOB_TIMEOUT_MINUTES", None)
            os.environ.pop("CI_JOB_STARTED_EPOCH", None)
            os.environ.pop(PIPE.TEST_PROJECT_TIMEOUT_ENV, None)
            PIPE.run_unit_tests(prepared, repository=BUILDS)
        self.assertEqual(2, len(recorded_timeouts))
        self.assertEqual("test/A space/A.Tests.csproj", recorded_timeouts[0][0])
        self.assertAlmostEqual(57.0, recorded_timeouts[0][1], places=3)
        self.assertEqual("test/Z.Tests/Z.Tests.csproj", recorded_timeouts[1][0])
        self.assertAlmostEqual(32.0, recorded_timeouts[1][1], places=3)

        # 3b. A 60-minute job budget scales above 900s (3600 - 120 = 3480s), falls back to 900s when unbounded,
        # and still honors an explicit HEXALITH_CI_TEST_PROJECT_TIMEOUT_SECONDS cap.
        for label, doc_budget, env_overrides, expected_first in (
            ("60m-scales-above-900", 60, {}, 3480.0),
            ("unbounded-falls-back-to-900", None, {}, 900.0),
            ("explicit-cap-under-60m", 60, {PIPE.TEST_PROJECT_TIMEOUT_ENV: "45"}, 45.0),
            ("env-budget-overrides-doc", 180, {"CI_JOB_TIMEOUT_MINUTES": "60"}, 3480.0),
        ):
            with self.subTest(budget_case=label):
                recorded_timeouts.clear()
                clock[0] = 2000.0
                doc = dict(self.document)
                if doc_budget is None:
                    doc.pop("ciTimeoutMinutes", None)
                else:
                    doc["ciTimeoutMinutes"] = doc_budget
                case_prepared = PIPE.PreparedConfig(self.root, self.root, doc, "Fixture.slnx", "global.json", ())
                with (mock.patch.dict(os.environ, env_overrides, clear=False),
                      mock.patch.object(PIPE, "classified_projects", return_value=PIPE.TestProjects((hung_project,), (), ())),
                      mock.patch.object(PIPE, "evaluated_properties", return_value=props),
                      mock.patch.object(PIPE, "run_command", side_effect=fake_run),
                      mock.patch.object(PIPE.time, "monotonic", side_effect=lambda: clock[0])):
                    if "CI_JOB_TIMEOUT_MINUTES" not in env_overrides:
                        os.environ.pop("CI_JOB_TIMEOUT_MINUTES", None)
                    os.environ.pop("CI_JOB_STARTED_EPOCH", None)
                    if PIPE.TEST_PROJECT_TIMEOUT_ENV not in env_overrides:
                        os.environ.pop(PIPE.TEST_PROJECT_TIMEOUT_ENV, None)
                    PIPE.run_unit_tests(case_prepared, repository=BUILDS)
                self.assertEqual(1, len(recorded_timeouts))
                self.assertAlmostEqual(expected_first, recorded_timeouts[0][1], places=3)

        # 3c. job-timeout-minutes takes precedence over ciTimeoutMinutes in both unit and integration stages,
        # and ci.yml Stage 3 forwards CI_JOB_TIMEOUT_MINUTES and CI_JOB_STARTED_EPOCH.
        doc_precedence = dict(self.document, ciTimeoutMinutes=360)
        doc_precedence["job-timeout-minutes"] = 30
        prec_prepared = PIPE.PreparedConfig(self.root, self.root, doc_precedence, "Fixture.slnx", "global.json", ())
        for stage_name, runner_fn, stage_classified in (
            ("unit", lambda: PIPE.run_unit_tests(prec_prepared, repository=BUILDS),
             PIPE.TestProjects((hung_project,), (), ())),
            ("integration", lambda: PIPE.run_integration_tests(prec_prepared, repository=BUILDS),
             PIPE.TestProjects((), ("test/Fixture.IntegrationTests.csproj",), ())),
        ):
            with self.subTest(precedence_stage=stage_name):
                recorded_timeouts.clear()
                clock[0] = 3000.0
                with (mock.patch.dict(os.environ, {}, clear=False),
                      mock.patch.object(PIPE, "classified_projects", return_value=stage_classified),
                      mock.patch.object(PIPE, "evaluated_properties", return_value=props),
                      mock.patch.object(PIPE, "run_command", side_effect=fake_run),
                      mock.patch.object(PIPE.time, "monotonic", side_effect=lambda: clock[0])):
                    os.environ.pop("CI_JOB_TIMEOUT_MINUTES", None)
                    os.environ.pop("CI_JOB_STARTED_EPOCH", None)
                    os.environ.pop(PIPE.TEST_PROJECT_TIMEOUT_ENV, None)
                    runner_fn()
                self.assertEqual(1, len(recorded_timeouts))
                # 30m = 1800s; reserve = min(120, 1800 * 0.05) = 90s -> 1710s (not 360m -> 21480s).
                self.assertAlmostEqual(1710.0, recorded_timeouts[0][1], places=3)
        ci_workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        unit_stage_block = ci_workflow.split("- name: Stage 3 unit tests", 1)[1].split("- name: ", 1)[0]
        self.assertIn("CI_JOB_TIMEOUT_MINUTES: ${{ inputs.job-timeout-minutes }}", unit_stage_block)
        self.assertIn("CI_JOB_STARTED_EPOCH: ${{ steps.job-started.outputs.epoch }}", unit_stage_block)

        # 4. Invalid timeout or budget environment variables fail closed before launching tests.
        for env_updates in (
            {PIPE.TEST_PROJECT_TIMEOUT_ENV: "0"},
            {PIPE.TEST_PROJECT_TIMEOUT_ENV: "-5"},
            {PIPE.TEST_PROJECT_TIMEOUT_ENV: "nan"},
            {PIPE.TEST_PROJECT_TIMEOUT_ENV: "inf"},
            {PIPE.TEST_PROJECT_TIMEOUT_ENV: "abc"},
            {"CI_JOB_TIMEOUT_MINUTES": "0"},
            {"CI_JOB_TIMEOUT_MINUTES": "bad"},
            {"CI_JOB_TIMEOUT_MINUTES": "1", "CI_JOB_STARTED_EPOCH": "0"},
            {"CI_JOB_TIMEOUT_MINUTES": "1", "CI_JOB_STARTED_EPOCH": "bad"},
        ):
            with self.subTest(env_updates=env_updates):
                (self.root / "commands.jsonl").unlink(missing_ok=True)
                env = self.environment.copy()
                env.update(env_updates)
                self.environment = env
                try:
                    result = self.invoke("--phase", "unit")
                finally:
                    self.environment = original_env
                self.assertEqual(1, result.returncode, result.stdout + result.stderr)
                self.assertIn("positive finite number", result.stderr)
                self.assertFalse(any(command[0] == "test" for command in self.commands()))

    def test_bounded_timeout_preserves_passing_failing_and_multitarget_timeout_stop(self):
        # Passing MTP tests preserve test_flags filtering, --stop-on-fail off, and omit --hangdump.
        env = self.environment.copy()
        env[PIPE.TEST_PROJECT_TIMEOUT_ENV] = "30"
        original_env = self.environment
        self.environment = env
        try:
            passed = self.invoke("--phase", "unit")
        finally:
            self.environment = original_env
        self.assertEqual(0, passed.returncode, passed.stdout + passed.stderr)
        tests = [command for command in self.commands() if command[0] == "test"]
        self.assertEqual(2, len(tests))
        for command in tests:
            self.assertNotIn("--hangdump", command)
            self.assertNotIn("-noAutoResponse", command)
            self.assertNotIn("-warnaserror", command)
            self.assertEqual(["--stop-on-fail", "off"], command[-2:])

        # Failing test project still preserves exact non-zero product exit code under bounded timeout.
        (self.root / "commands.jsonl").unlink(missing_ok=True)
        self.data["fail_project"] = "test/A space/A.Tests.csproj"
        self.environment = env
        try:
            failed = self.invoke("--phase", "unit")
        finally:
            self.environment = original_env
        self.assertEqual(23, failed.returncode, failed.stdout + failed.stderr)
        self.assertEqual(1, sum(command[0] == "test" for command in self.commands()))

        # Multi-target project that times out on its first TFM stops without starting the second TFM.
        (self.root / "commands.jsonl").unlink(missing_ok=True)
        self.data.pop("fail_project", None)
        self.document["tests"]["reports"] = {"trx": True}
        self.data.update(cross=True, hang_project="test/A space/A.Tests.csproj", hang_framework="net11.0")
        env[PIPE.TEST_PROJECT_TIMEOUT_ENV] = "0.4"
        self.environment = env
        try:
            hung = self.invoke("--phase", "unit")
        finally:
            self.environment = original_env
        self.assertEqual(1, hung.returncode, hung.stdout + hung.stderr)
        self.assertIn("test/A space/A.Tests.csproj (net11.0)", hung.stderr)
        tests = [command for command in self.commands() if command[0] == "test"]
        self.assertEqual(["net11.0"], [command[command.index("--framework") + 1] for command in tests])

    def test_multitarget_earlier_product_failure_preserved_on_subsequent_budget_or_timeout(self):
        project = "test/A space/A.Tests.csproj"
        outer_props = {"IsTestProject": "true", "TargetFramework": "", "TargetFrameworks": "net11.0;net11.0-windows",
                       "IsCrossTargetingBuild": "true", "XunitTestProject": "true", "TargetPath": ""}
        inner_props = {"IsTestProject": "true", "TargetFramework": "net11.0", "TargetFrameworks": "",
                       "IsCrossTargetingBuild": "false", "XunitTestProject": "true",
                       "TargetPath": str(self.root / "bin/Release/net11.0/A.Tests.dll")}

        def fake_eval(root, proj, *, framework="", **kwargs):
            return inner_props if framework else outer_props

        # Path A: First TFM fails with exit code 23; before second TFM starts, job budget (and per-project budget) is exhausted.
        for case, env_overrides, job_minutes, advance, expected_diag in (
            ("job-budget-exhausted", {}, 1, 60.0, "exceeded remaining job timeout budget before starting"),
            ("project-budget-exhausted", {PIPE.TEST_PROJECT_TIMEOUT_ENV: "10"}, 60, 15.0, "exceeded per-project timeout"),
        ):
            with self.subTest(case=case):
                clock = [4000.0]
                invoked_frameworks: list[str] = []

                def run_budget(arguments, root, *, capture=False, timeout=None):
                    fw = arguments[arguments.index("--framework") + 1]
                    invoked_frameworks.append(fw)
                    clock[0] += advance
                    raise PIPE.PipelineError(f"{fw} product failure", 23)

                stderr = io.StringIO()
                with (mock.patch.dict(os.environ, env_overrides, clear=False),
                      mock.patch.object(PIPE, "evaluated_properties", side_effect=fake_eval),
                      mock.patch.object(PIPE, "run_command", side_effect=run_budget),
                      mock.patch.object(PIPE.time, "monotonic", side_effect=lambda: clock[0]),
                      contextlib.redirect_stderr(stderr)):
                    os.environ.pop("CI_JOB_TIMEOUT_MINUTES", None)
                    os.environ.pop("CI_JOB_STARTED_EPOCH", None)
                    if PIPE.TEST_PROJECT_TIMEOUT_ENV not in env_overrides:
                        os.environ.pop(PIPE.TEST_PROJECT_TIMEOUT_ENV, None)
                    with self.assertRaises(PIPE.PipelineError) as raised:
                        PIPE.execute_test_projects(
                            self.root, (project,), runner="Microsoft.Testing.Platform", stage="Unit",
                            reports={"trx": True}, job_timeout_minutes=job_minutes,
                        )
                self.assertEqual(23, raised.exception.returncode)
                self.assertNotIsInstance(raised.exception, PIPE.CommandTimeoutError)
                self.assertEqual(["net11.0"], invoked_frameworks)
                self.assertIn(expected_diag, stderr.getvalue())
                self.assertIn(f"{project} (net11.0-windows)", stderr.getvalue())

        # Path B: First TFM fails with exit code 23; second TFM times out with CommandTimeoutError.
        clock = [5000.0]
        invoked_frameworks = []

        def run_timeout(arguments, root, *, capture=False, timeout=None):
            fw = arguments[arguments.index("--framework") + 1]
            invoked_frameworks.append(fw)
            if fw == "net11.0":
                raise PIPE.PipelineError("net11.0 product failure", 23)
            raise PIPE.CommandTimeoutError("second tfm hung")

        stderr = io.StringIO()
        with (mock.patch.dict(os.environ, {PIPE.TEST_PROJECT_TIMEOUT_ENV: "10"}, clear=False),
              mock.patch.object(PIPE, "evaluated_properties", side_effect=fake_eval),
              mock.patch.object(PIPE, "run_command", side_effect=run_timeout),
              mock.patch.object(PIPE.time, "monotonic", side_effect=lambda: clock[0]),
              contextlib.redirect_stderr(stderr)):
            os.environ.pop("CI_JOB_TIMEOUT_MINUTES", None)
            os.environ.pop("CI_JOB_STARTED_EPOCH", None)
            with self.assertRaises(PIPE.PipelineError) as raised:
                PIPE.execute_test_projects(
                    self.root, (project,), runner="Microsoft.Testing.Platform", stage="Unit",
                    reports={"trx": True}, job_timeout_minutes=60,
                )
        self.assertEqual(23, raised.exception.returncode)
        self.assertNotIsInstance(raised.exception, PIPE.CommandTimeoutError)
        self.assertEqual(["net11.0", "net11.0-windows"], invoked_frameworks)
        self.assertIn("Unit tests timed out", stderr.getvalue())
        self.assertIn(f"{project} (net11.0-windows)", stderr.getvalue())

    def test_reported_multitargets_are_isolated_and_complete_before_next_project(self):
        self.document["tests"]["reports"] = {"trx": True}
        self.data.update(cross=True, fail_project="test/A space/A.Tests.csproj")
        result = self.invoke()
        self.assertEqual(23, result.returncode, result.stdout + result.stderr)
        tests = [command for command in self.commands() if command[0] == "test"]
        self.assertEqual(["net11.0", "net11.0-windows"], [command[command.index("--framework") + 1] for command in tests])
        directories = [command[command.index("--results-directory") + 1] for command in tests]
        self.assertEqual(2, len(set(directories)))
        self.assertTrue(all(command[2] == "test/A space/A.Tests.csproj" for command in tests))
        for command in tests:
            self.assertIn("--report-xunit-trx", command)
            self.assertEqual(["--stop-on-fail", "off"], command[-2:])

    def test_later_framework_product_exit_wins_over_an_earlier_report_error(self):
        self.document["tests"]["reports"] = {"trx": True}
        self.data.update(cross=True, missing_trx_frameworks=["net11.0"],
                         fail_project="test/A space/A.Tests.csproj", fail_framework="net11.0-windows")
        result = self.invoke("--phase", "unit")
        self.assertEqual(23, result.returncode, result.stdout + result.stderr)
        tests = [command for command in self.commands() if command[0] == "test"]
        self.assertEqual(["net11.0", "net11.0-windows"], [command[command.index("--framework") + 1] for command in tests])

    def test_unit_only_coverage_gate_fails_in_the_actual_unit_caller(self):
        first = "test/A space/A.Tests.csproj"
        self.document["tests"]["reports"] = {"trx": True, "coverage": {
            "projects": [first], "lineScope": ["src/Product/"], "minimumLine": 80}}
        self.data["coverage_hits"] = 0
        result = self.invoke("--phase", "unit")
        self.assertEqual(1, result.returncode, result.stdout + result.stderr)
        self.assertIn("line coverage 0.00%", result.stderr)

    def test_cross_stage_coverage_gate_fails_only_after_all_selected_projects_run(self):
        first = "test/A space/A.Tests.csproj"
        integration = "test/Fixture.IntegrationTests.csproj"
        self.document["tests"]["reports"] = {"trx": True, "coverage": {
            "projects": [first, integration], "lineScope": ["src/Product/"], "minimumLine": 80}}
        self.data["coverage_hits"] = 0
        unit = self.invoke("--phase", "unit")
        self.assertEqual(0, unit.returncode, unit.stdout + unit.stderr)
        result = self.invoke("--phase", "integration")
        self.assertEqual(1, result.returncode, result.stdout + result.stderr)
        self.assertIn("line coverage 0.00%", result.stderr)
        self.assertIn(integration, [call[2] for call in self.commands() if call[0] == "test"])

    def test_trx_only_tampering_stops_the_integration_caller_before_any_test(self):
        self.document["tests"]["reports"] = {"trx": True}
        unit = self.invoke("--phase", "unit")
        self.assertEqual(0, unit.returncode, unit.stdout + unit.stderr)
        manifest = json.loads((self.root / "TestResults/shared-ci/unit.json").read_text())
        report = self.root / manifest["results"][0]["paths"][0]
        report.unlink()
        before = len([call for call in self.commands() if call[0] == "test"])
        result = self.invoke("--phase", "integration")
        self.assertEqual(1, result.returncode, result.stdout + result.stderr)
        self.assertIn("report changed after collection or is missing", result.stderr)
        self.assertEqual(before, len([call for call in self.commands() if call[0] == "test"]))

    def test_required_results_cannot_be_missing_or_reused_from_a_previous_invocation(self):
        self.document["tests"]["reports"] = {"trx": True}
        passed = self.invoke("--phase", "unit")
        self.assertEqual(0, passed.returncode, passed.stdout + passed.stderr)
        self.data["missing_trx"] = True
        refused = self.invoke("--phase", "unit")
        self.assertEqual(1, refused.returncode, refused.stdout + refused.stderr)
        self.assertIn("missing required *.trx", refused.stderr)
        index = json.loads((self.root / "TestResults/shared-ci/unit.json").read_text())
        self.assertFalse(index["complete"])

    def test_coverage_collects_unit_and_integration_without_enforcing_partial_thresholds(self):
        first = "test/A space/A.Tests.csproj"
        integration = "test/Fixture.IntegrationTests.csproj"
        self.document["tests"]["reports"] = {"trx": True, "coverage": {
            "projects": [first, integration], "lineScope": ["src/Product/"], "minimumLine": 80,
            "lineComparison": "greater-than", "branchTargets": ["src/Product/Target.cs"], "minimumBranch": 100}}
        unit = self.invoke("--phase", "unit")
        self.assertEqual(0, unit.returncode, unit.stdout + unit.stderr)
        complete = self.invoke("--phase", "integration")
        self.assertEqual(0, complete.returncode, complete.stdout + complete.stderr)
        self.assertIn("100.00% (1/1)", complete.stdout)
        self.assertIn("100.00% (2/2)", complete.stdout)
        for call in self.commands():
            if call[0] == "test" and call[2] in (first, integration):
                self.assertIn("--coverage", call)

    def test_coverage_report_failure_preserves_original_failed_project_exit(self):
        first = "test/A space/A.Tests.csproj"
        self.document["tests"]["reports"] = {"trx": True, "coverage": {"projects": [first]}}
        self.data.update(missing_coverage=True, fail_project=first)
        result = self.invoke("--phase", "unit")
        self.assertEqual(23, result.returncode, result.stdout + result.stderr)
        self.assertIn("Test report diagnostics", result.stderr)
        self.assertIn("missing required coverage.cobertura.xml", result.stderr)

    def test_additional_product_test_is_built_in_stage_two_and_admitted_to_discovery(self):
        additional = "outside/Payload.Tests.csproj"
        (self.root / additional).parent.mkdir()
        (self.root / additional).write_text("<Project />")
        self.data["projects"][additional] = True
        self.document["tests"]["additional"] = [additional]
        # The fake SDK solution list must exclude the extra admitted project.
        self.data["outside_solution"] = [additional]
        result = self.invoke()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        commands = self.commands()
        self.assertEqual([str(self.root / "Fixture.slnx"), str(self.root / additional)],
                         [call[1] for call in commands if call[0] == "restore"])
        self.assertEqual([str(self.root / "Fixture.slnx"), str(self.root / additional)],
                         [call[1] for call in commands if call[0] == "build"])
        self.assertIn(additional, [call[2] for call in commands if call[0] == "test"])

    def test_leading_dash_additional_test_project_is_passed_as_an_absolute_path(self):
        additional = "-extra.csproj"
        project = self.root / additional
        project.write_text("<Project />")
        self.data["projects"][additional] = True
        self.document["tests"]["additional"] = [additional]
        self.data["outside_solution"] = [additional]
        result = self.invoke()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        commands = self.commands()
        self.assertEqual([["restore", str(self.root / "Fixture.slnx")],
                          ["build", str(self.root / "Fixture.slnx")],
                          ["restore", str(project)],
                          ["build", str(project)]],
                         [call[:2] for call in commands if call[0] in {"restore", "build"}])

    def test_missing_additional_test_project_raises_pipeline_error(self):
        missing = "outside/Missing.Tests.csproj"
        self.document["tests"]["additional"] = [missing]
        prepared = PIPE.PreparedConfig(self.root, self.root, self.document, "Fixture.slnx", "global.json", ())
        with (mock.patch.object(PIPE, "run_command") as run_mock,
              mock.patch.object(PIPE, "solution_projects", return_value=())):
            with self.assertRaises(PIPE.PipelineError) as raised:
                PIPE.restore_and_build(prepared)
        self.assertEqual(f"additional test project does not exist: {missing}", str(raised.exception))
        self.assertEqual(["restore", "build"], [call.args[0][1] for call in run_mock.call_args_list])

    def test_additional_library_cannot_masquerade_as_a_test(self):
        self.document["tests"]["additional"] = ["src/Ordinary.csproj"]
        result = self.invoke()
        self.assertEqual(1, result.returncode, result.stdout + result.stderr)
        self.assertIn("not an evaluated test project", result.stderr)
        self.assertFalse(any(call[0] == "test" for call in self.commands()))

    def test_restore_and_build_failures_stop_before_discovery(self):
        for failing_command in ("restore", "build"):
            with self.subTest(command=failing_command):
                (self.root / "commands.jsonl").unlink(missing_ok=True)
                self.data["failure"] = failing_command
                result = self.invoke()
                self.assertEqual(17, result.returncode, result.stderr)
                expected = shlex.join(["dotnet", failing_command, str(self.root / "Fixture.slnx")])
                self.assertIn(expected + " ", result.stderr)
                self.assertEqual(["restore"] if failing_command == "restore" else ["restore", "build"],
                                 [command[0] for command in self.commands()])

    def test_failed_discovery_commands_report_their_captured_output(self):
        for failing_command in ("sln", "msbuild"):
            with self.subTest(command=failing_command):
                (self.root / "commands.jsonl").unlink(missing_ok=True)
                self.data["failure"] = failing_command
                result = self.invoke()
                self.assertEqual(17, result.returncode, result.stdout + result.stderr)
                self.assertIn("fake-sdk-stdout-marker", result.stderr)
                self.assertIn("fake-sdk-stderr-marker", result.stderr)
                self.assertIn(f"dotnet {failing_command} ", result.stderr)
                self.assertFalse(any(command[0] == "test" for command in self.commands()))

    def test_composite_phase_sequence_restores_once_and_tests_only_in_unit(self):
        phases = {}
        for phase in ("prepare", "build", "unit"):
            before = len(self.commands())
            result = self.invoke("--phase", phase)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            phases[phase] = [command[0] for command in self.commands()[before:]]
        self.assertEqual([], phases["prepare"])
        self.assertEqual(["restore", "build"], phases["build"])
        self.assertNotIn("restore", phases["unit"])
        self.assertNotIn("build", phases["unit"])
        self.assertEqual(2, phases["unit"].count("test"))
        self.assertEqual(1, phases["unit"].count("sln"))
    def test_no_solution_does_not_invoke_sdk_or_require_global_json(self):
        self.document["solution"] = "none"
        (self.root / "global.json").unlink()
        result = self.invoke()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual([], self.commands())
        self.document["unknown"] = True
        result = self.invoke()
        self.assertEqual(1, result.returncode)
        self.assertIn("unknown keys", result.stderr)
        self.assertEqual([], self.commands())

    def test_vstest_is_positional_and_missing_runner_defaults_to_vstest(self):
        (self.root / "global.json").write_text(json.dumps({"sdk": {"version": "11.0.100"}}))
        result = self.invoke()
        self.assertEqual(0, result.returncode, result.stderr)
        for command in self.commands():
            if command[0] == "test":
                self.assertTrue(command[1].endswith(".csproj"))
                self.assertNotIn("--project", command)
                for flag in (*EXPECTED_PROPERTIES, *EXPECTED_ENGINE_FLAGS):
                    self.assertIn(flag, command)
                self.assertEqual(["--", "xUnit.StopOnFail=false"], command[-2:])

    def test_other_frameworks_receive_no_xunit_specific_arguments(self):
        self.data["xunit"] = False
        result = self.invoke()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        for command in self.commands():
            if command[0] == "test":
                self.assertNotIn("--stop-on-fail", command)
                self.assertNotIn("xUnit.StopOnFail=false", command)

    def test_unknown_overrides_and_disabled_exclusions_fail_without_tests(self):
        self.document["tests"]["integration"] = ["test/Unknown.csproj"]
        result = self.invoke()
        self.assertEqual(1, result.returncode)
        self.assertIn("unknown test projects", result.stderr)
        self.assertFalse(any(command[0] == "test" for command in self.commands()))
        self.document["tests"]["integration"] = []
        self.document["tests"]["exclude"] = {"test/Z.Tests/Z.Tests.csproj": "windows-tests"}
        result = self.invoke()
        self.assertEqual(1, result.returncode)
        self.assertIn("not an enabled hook or job", result.stderr)

    def test_integration_override_and_enabled_exclusion_are_the_only_overrides(self):
        self.document["tests"]["integration"] = ["test/Z.Tests/Z.Tests.csproj"]
        self.document["tests"]["exclude"] = {"test/A space/A.Tests.csproj": "after-unit-tests"}
        self.document["hooks"] = ["after-unit-tests"]
        result = self.invoke()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertFalse(any(command[0] == "test" for command in self.commands()))
        classification = next(json.loads(line) for line in result.stdout.splitlines() if line.startswith('{"unit"'))
        self.assertEqual({"unit": [], "integration": ["test/Fixture.IntegrationTests.csproj", "test/Z.Tests/Z.Tests.csproj"],
                          "excluded": ["test/A space/A.Tests.csproj"]}, classification)
        # An exclusion takes precedence over an integration-stage name.
        document = configuration()
        document.update(hooks=["after-unit-tests"],
                        tests={"integration": [], "exclude": {"test/A.IntegrationTests.csproj": "after-unit-tests"}, "minimumExpectedTests": {}, "failSkips": False})
        result = PIPE.classify_projects(("test/A.IntegrationTests.csproj", "test/B.Tests.csproj"), document,
                                        repository=BUILDS)
        self.assertEqual(PIPE.TestProjects(("test/B.Tests.csproj",), (), ("test/A.IntegrationTests.csproj",)), result)

    def test_count_and_skip_policies_apply_once_and_keep_failure_order(self):
        first = "test/A space/A.Tests.csproj"
        self.document["tests"].update(minimumExpectedTests={first: 2}, failSkips=True)
        result = self.invoke("--phase", "unit")
        self.assertEqual(0, result.returncode, result.stderr)
        tests = [call for call in self.commands() if call[0] == "test"]
        self.assertEqual(2, len(tests))
        self.assertEqual(1, tests[0].count("--minimum-expected-tests"))
        self.assertEqual(["--stop-on-fail", "off", "--minimum-expected-tests", "2", "--fail-skips", "on"], tests[0][-6:])
        # failSkips applies to every project, including one without a floor.
        self.assertEqual(["--stop-on-fail", "off", "--fail-skips", "on"], tests[1][-4:])
        self.assertNotIn("--minimum-expected-tests", tests[1])
        for changes, expected in (({"test_count": 1}, 24), ({"skipped": True}, 25)):
            with self.subTest(changes=changes):
                (self.root / "commands.jsonl").unlink()
                (self.root / "tests-completed").unlink()
                self.data.update(changes)
                result = self.invoke("--phase", "unit")
                self.assertEqual(expected, result.returncode, result.stderr)
                self.assertEqual([first], [call[2] for call in self.commands() if call[0] == "test"])
                self.assertEqual(2, len((self.root / "tests-completed").read_text().splitlines()))
                for key in changes:
                    del self.data[key]

    def test_integration_phase_applies_count_and_skip_policies(self):
        integration = "test/Fixture.IntegrationTests.csproj"
        self.document["tests"].update(minimumExpectedTests={integration: 2}, failSkips=True)
        result = self.invoke("--phase", "integration")
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        tests = [call for call in self.commands() if call[0] == "test"]
        self.assertEqual([integration], [call[2] for call in tests])
        self.assertEqual(["--stop-on-fail", "off", "--minimum-expected-tests", "2", "--fail-skips", "on"], tests[0][-6:])
        (self.root / "commands.jsonl").unlink()
        self.data["test_count"] = 1
        result = self.invoke("--phase", "integration")
        self.assertEqual(24, result.returncode, result.stdout + result.stderr)
        self.assertEqual([integration], [call[2] for call in self.commands() if call[0] == "test"])
        self.assertIn(f"dotnet test --project {integration} ", result.stderr)
        self.assertIn("--minimum-expected-tests 2 --fail-skips on failed (24)", result.stderr)

    def test_unsupported_policy_and_unknown_or_excluded_minimum_fail_before_testing(self):
        first = "test/A space/A.Tests.csproj"
        integration = "test/Fixture.IntegrationTests.csproj"
        self.document["tests"]["minimumExpectedTests"] = {first: 2}
        for setup, diagnostic in (({"xunit": False}, "require Microsoft.Testing.Platform"),
                                  ({"metadata": {integration: {"XunitTestProject": "false"}}},
                                   f"{integration}: minimumExpectedTests and failSkips require Microsoft.Testing.Platform with xUnit")):
            self.document["tests"]["failSkips"] = True
            self.data.update(setup)
            result = self.invoke("--phase", "unit")
            self.assertEqual(1, result.returncode, result.stderr)
            self.assertIn(diagnostic, result.stderr)
            self.assertFalse(any(call[0] == "test" for call in self.commands()))
            for key in setup:
                del self.data[key]
        self.document["tests"]["minimumExpectedTests"] = {"test/Unknown.csproj": 1}
        result = self.invoke()
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("unknown test projects", result.stderr)
        self.document["tests"].update(minimumExpectedTests={first: 1}, exclude={first: "after-unit-tests"})
        self.document["hooks"] = ["after-unit-tests"]
        result = self.invoke()
        self.assertIn("excluded project", result.stderr)
        self.assertFalse(any(call[0] == "test" for call in self.commands()))

    def test_broken_sdk_discovery_and_metadata_fail_closed(self):
        for option in ("broken_list", "broken_metadata"):
            with self.subTest(option=option):
                self.data[option] = True
                result = self.invoke()
                self.assertEqual(1, result.returncode, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertFalse(any(command[0] == "test" for command in self.commands()))
                del self.data[option]

    def test_cross_targeting_evaluates_each_inner_build_and_rejects_disagreement(self):
        self.data["cross"] = True
        # MSBuild preserves property whitespace; the SDK trims and drops empty entries.
        for frameworks in ("net11.0;net11.0-windows", "\n    net11.0;\n    net11.0-windows;\n  "):
            with self.subTest(frameworks=frameworks):
                (self.root / "commands.jsonl").unlink(missing_ok=True)
                self.data["frameworks"] = frameworks
                result = self.invoke()
                self.assertEqual(0, result.returncode, result.stderr)
                evaluations = [command for command in self.commands() if command[0] == "msbuild"]
                inner = {argument for command in evaluations for argument in command
                         if argument.startswith("-p:TargetFramework=")}
                self.assertEqual({"-p:TargetFramework=net11.0", "-p:TargetFramework=net11.0-windows"}, inner)
                # xUnit identity comes from the inner builds, so completion still holds.
                tests = {command[2]: command for command in self.commands() if command[0] == "test"}
                self.assertEqual(["--stop-on-fail", "off"], tests["test/A space/A.Tests.csproj"][-2:])
        self.data["inconsistent"] = True
        result = self.invoke()
        self.assertEqual(1, result.returncode)
        self.assertIn("differs across target frameworks", result.stderr)

    def test_outer_and_inner_test_identity_disagreement_fails_without_tests(self):
        self.data.update(cross=True, outer_only=True)
        result = self.invoke()
        self.assertEqual(1, result.returncode, result.stdout + result.stderr)
        self.assertIn("outer and inner IsTestProject disagree", result.stderr)
        self.assertFalse(any(command[0] == "test" for command in self.commands()))

    def test_unit_execution_order_is_ordinal_not_case_insensitive(self):
        self.data["projects"] = {"test/b.Tests/b.Tests.csproj": True, "test/C.Tests/C.Tests.csproj": True}
        for project in self.data["projects"]:
            (self.root / project).parent.mkdir(parents=True, exist_ok=True)
            (self.root / project).write_text("<Project />", encoding="utf-8")
        result = self.invoke()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(["test/C.Tests/C.Tests.csproj", "test/b.Tests/b.Tests.csproj"],
                         [command[2] for command in self.commands() if command[0] == "test"])

    def test_prepare_publishes_validated_workflow_outputs(self):
        output = self.root / "github-output"
        self.environment["GITHUB_OUTPUT"] = str(output)
        result = self.invoke("--phase", "prepare")
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(["solution=Fixture.slnx", "global-json=global.json", "submodules=[]", "additional-test-projects=[]",
                          "module-manifest=", "windows-checkout=null", "source-revision=", "module-authority="],
                         output.read_text().splitlines())
        output.unlink()
        self.document["solution"] = "none"
        result = self.invoke("--phase", "prepare")
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(["solution=none", "global-json=", "submodules=[]", "additional-test-projects=[]",
                          "module-manifest=", "windows-checkout=null", "source-revision=", "module-authority="], output.read_text().splitlines())
        self.assertEqual([], self.commands())

    def test_unit_outputs_are_published_only_on_success_and_include_e2e_inference(self):
        output = self.root / "github-output"
        self.environment["GITHUB_OUTPUT"] = str(output)
        self.document.update(dapr=True, registry=True, readmeSamples=True, hooks=["after-unit-tests", "nightly"],
                             npmWorkspaces=["tests/e2e"], dotnetTools=True)
        project = "test/Browser.E2E.csproj"
        self.data["projects"][project] = True
        (self.root / project).write_text("<Project />")
        result = self.invoke("--phase", "unit")
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual({"dapr": "true", "registry": "true", "browsers": "true", "aspire": "false",
                          "npmWorkspaces": '["tests/e2e"]', "dotnetTools": "true", "prerequisites": '{}', "additional-projects": '[]',
                          "after-unit-tests": "true", "after-integration-tests": "false", "readmeSamples": "true"},
                         dict(line.split("=", 1) for line in output.read_text().splitlines()))
        output.unlink()
        self.data["fail_project"] = "test/A space/A.Tests.csproj"
        result = self.invoke("--phase", "unit")
        self.assertEqual(23, result.returncode, result.stderr)
        self.assertFalse(output.exists())

    def test_sample_phase_requires_successful_unit_handoff_and_rejects_configuration_drift(self):
        self.document.update(readmeSamples=True)
        self.environment["CI_STAGE_STATE"] = str(self.root / "state.json")
        result = self.invoke("--phase", "unit")
        self.assertEqual(0, result.returncode, result.stderr)
        self.document["docs"] = "warn"
        result = self.invoke("--phase", "samples")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("matching successful unit stage state", result.stderr)

    def test_integration_phase_orders_projects_and_preserves_first_failure(self):
        self.document["tests"]["integration"] = ["test/A space/A.Tests.csproj", "test/Z.Tests/Z.Tests.csproj"]
        self.data["fail_project"] = "test/Fixture.IntegrationTests.csproj"
        result = self.invoke("--phase", "integration")
        self.assertEqual(23, result.returncode, result.stdout + result.stderr)
        commands = self.commands()
        self.assertFalse(any(command[0] in ("restore", "build") for command in commands))
        tests = [command for command in commands if command[0] == "test"]
        self.assertEqual(["test/A space/A.Tests.csproj", "test/Fixture.IntegrationTests.csproj"],
                         [command[2] for command in tests])
        self.assertEqual(4, len((self.root / "tests-completed").read_text().splitlines()))
        self.assertTrue(all("--no-build" in command and "--no-restore" in command for command in tests))

    def test_prepared_input_outputs_are_only_enabled_in_ordinary_ci(self):
        document = configuration() | {
            "prerequisites": {"rollout": {"fixture": True}, "tlsTrust": True},
            "preparedOci": [{"fixture": True}],
        }
        prepared = PIPE.PreparedConfig(self.root, self.root, document, "Fixture.slnx", "global.json", ())
        projects = PIPE.TestProjects((), (), ())
        with mock.patch.object(PIPE, "publish_outputs") as capture:
            PIPE.write_stage_outputs(prepared, projects)
            default, = capture.call_args.args
            self.assertNotIn("prepared-inputs", default)
            self.assertNotIn("rollout-inputs", default)
            self.assertEqual({"tlsTrust": True}, json.loads(default["prerequisites"]))
            PIPE.write_stage_outputs(prepared, projects, prepare_shared_inputs=True)
            enabled, = capture.call_args.args
            self.assertEqual(default | {"prepared-inputs": "true", "rollout-inputs": "true"}, enabled)

    def test_no_solution_integration_and_stage_outputs_require_no_sdk(self):
        self.document.update(solution="none", registry=True)
        (self.root / "global.json").unlink()
        output = self.root / "github-output"
        self.environment["GITHUB_OUTPUT"] = str(output)
        for phase in ("unit", "integration"):
            result = self.invoke("--phase", phase)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertTrue(all(line.endswith("=false") or line in ("npmWorkspaces=[]", "prerequisites={}", "additional-projects=[]")
                            for line in output.read_text().splitlines()))
        self.assertEqual([], self.commands())

    def test_builds_module_root_is_workspace_relative_without_builds_gitlink(self):
        fixture = self.root / "Samples/Fixture"
        (fixture / ".github").mkdir(parents=True)
        document = configuration()
        document.update(buildsTag="v1.0.0", submodules=["references/Extra"])
        (fixture / ".github/hexalith-ci.json").write_text(json.dumps(document))
        (fixture / "Fixture.slnx").write_text("<Solution />")
        (fixture / "global.json").write_bytes((self.root / "global.json").read_bytes())
        (self.root / "Samples/Expected").mkdir()
        prepared = PIPE.prepare_config(self.root, repository=BUILDS, module_root="Samples/Fixture",
                                       expected_source="Samples/Expected")
        self.assertEqual(fixture.resolve(), prepared.root)
        self.assertEqual("Samples/Fixture/Fixture.slnx", prepared.solution)
        self.assertEqual("Samples/Fixture/global.json", prepared.global_json)
        self.assertEqual(("Samples/Fixture/references/Extra",), prepared.submodules)
        with self.assertRaisesRegex(PIPE.PipelineError, "requires module-root"):
            PIPE.prepare_config(self.root, repository=BUILDS, expected_source="Samples/Expected")
        with self.assertRaisesRegex(PIPE.PipelineError, "expected-source does not exist"):
            PIPE.prepare_config(self.root, repository=BUILDS, module_root="Samples/Fixture",
                                expected_source="Samples/Missing")

    def test_workflow_environment_supplies_repository_and_test_only_context(self):
        fixture = self.root / "Samples/Fixture"
        (fixture / ".github").mkdir(parents=True)
        document = configuration()
        document["buildsTag"] = "v1.0.0"
        (fixture / ".github/hexalith-ci.json").write_text(json.dumps(document))
        (fixture / "Fixture.slnx").write_text("<Solution />")
        (fixture / "global.json").write_bytes((self.root / "global.json").read_bytes())
        (self.root / "Samples/Expected").mkdir()
        output = self.root / "github-output"
        environment = dict(self.environment, GITHUB_OUTPUT=str(output), CI_REPOSITORY=BUILDS,
                           CI_MODULE_ROOT="Samples/Fixture", CI_EXPECTED_SOURCE="Samples/Expected")

        def prepare():
            return subprocess.run([sys.executable, "-I", "-S", str(SCRIPT), "--workspace", str(self.root),
                                   "--phase", "prepare"], env=environment, text=True,
                                  capture_output=True, check=False)

        result = prepare()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(["solution=Samples/Fixture/Fixture.slnx", "global-json=Samples/Fixture/global.json",
                          "submodules=[]", "additional-test-projects=[]", "module-manifest=", "windows-checkout=null",
                          "source-revision=", "module-authority="], output.read_text().splitlines())
        environment["CI_REPOSITORY"] = "Example/Module"
        result = prepare()
        self.assertEqual(1, result.returncode, result.stdout + result.stderr)
        self.assertIn("test-only", result.stderr)
        self.assertEqual([], self.commands())

    def test_unsafe_paths_and_symlink_escapes_fail_closed(self):
        for value in ("", "/absolute.slnx", "a\\b.slnx", "C:drive.slnx", "a/../b.slnx", "./a.slnx",
                      "a//b.slnx", "${{ github.token }}.slnx", "a\nb.slnx", "a\x85b.slnx"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(PIPE.PipelineError, "unsafe solution path"):
                    PIPE.contained_path(self.root, value, kind="solution")
        outside = tempfile.TemporaryDirectory(prefix="ci-outside-")
        self.addCleanup(outside.cleanup)
        (Path(outside.name) / "Escape.slnx").write_text("<Solution />")
        (Path(outside.name) / "Out.Tests.csproj").write_text("<Project />")
        (self.root / "Escape.slnx").symlink_to(Path(outside.name) / "Escape.slnx")
        with self.assertRaisesRegex(PIPE.PipelineError, "escapes its repository"):
            PIPE.contained_path(self.root, "Escape.slnx", kind="solution")
        (self.root / "linked").symlink_to(outside.name, target_is_directory=True)
        self.data["projects"]["linked/Out.Tests.csproj"] = True
        result = self.invoke()
        self.assertEqual(1, result.returncode, result.stdout + result.stderr)
        self.assertIn("unsupported or missing solution project", result.stderr)
        self.assertFalse(any(command[0] == "test" for command in self.commands()))

    def test_runner_metadata_and_test_only_inputs_fail_before_product_commands(self):
        for value in ({"runner": "unsupported"}, [], {"runner": False}):
            with self.subTest(value=value):
                (self.root / "global.json").write_text(json.dumps({"sdk": {"version": "11.0.100"}, "test": value}))
                result = self.invoke()
                self.assertEqual(1, result.returncode)
                self.assertEqual([], self.commands())
        with self.assertRaisesRegex(PIPE.PipelineError, "test-only"):
            PIPE.prepare_config(self.root, repository="Example/Module", module_root="Samples/Fixture")

    def test_workflow_owned_code_ignores_module_gitlink_and_pythonpath(self):
        poisoned = self.root / "references/Hexalith.Builds/Github/lib"
        poisoned.mkdir(parents=True)
        for name in ("ci_config.py", "ci_pipeline.py"):
            (poisoned / name).write_text("raise RuntimeError('module code was executed')")
        self.environment["PYTHONPATH"] = str(poisoned)
        # -P honors PYTHONPATH but omits the script directory, so only the
        # implementation's own leading import path can keep the poison out.
        for isolation in ("-I", "-P"):
            with self.subTest(isolation=isolation):
                result = self.invoke(isolation=isolation)
                self.assertEqual(0, result.returncode, result.stderr)


class ClassifierAndSubmoduleTests(unittest.TestCase):
    def test_vstest_output_overrides_cover_each_target_and_restore_exact_bytes(self):
        with tempfile.TemporaryDirectory(prefix="ci-output-config-") as temporary:
            root = Path(temporary)
            subprocess.run(["git", "init", "--quiet", "--initial-branch=main", str(root)], check=True)
            project = "test/Probe/Probe.csproj"
            (root / project).parent.mkdir(parents=True)
            (root / project).write_text("<Project />")
            original = b'{ "stopOnFail": true, "culture": "fr-FR", "parallelizeTestCollections": false }\n'
            configs = {}
            targets = {}
            for framework in ("net11.0", "net11.0-windows"):
                output = root / "artifacts" / framework
                output.mkdir(parents=True)
                targets[framework] = {"TargetPath": str(output / "Probe.dll")}
                # Exercise both supported xUnit JSON configuration file names.
                config = output / ("Probe.xunit.runner.json" if framework == "net11.0-windows" else "xunit.runner.json")
                config.write_bytes(original)
                configs[framework] = config
            properties = {"TargetFrameworks": "net11.0;net11.0-windows"}
            with mock.patch.object(PIPE, "evaluated_properties",
                                   side_effect=lambda root, project, framework: targets[framework]):
                with self.assertRaisesRegex(PIPE.PipelineError, "product failed"):
                    with PIPE.complete_xunit_vstest_configuration(root, project, properties):
                        for config in configs.values():
                            value = json.loads(config.read_text())
                            self.assertIs(False, value["stopOnFail"])
                            self.assertEqual("fr-FR", value["culture"])
                            self.assertIs(False, value["parallelizeTestCollections"])
                        raise PIPE.PipelineError("product failed", 23)
            for config in configs.values():
                self.assertEqual(original, config.read_bytes())
            subprocess.run(["git", "add", "--", str(configs["net11.0"])], cwd=root, check=True)
            with self.assertRaisesRegex(PIPE.PipelineError, "tracked runner configuration"):
                with PIPE.complete_xunit_vstest_configuration(root, project, {"TargetFrameworks": "", **targets["net11.0"]}):
                    self.fail("tracked build-output configuration must remain untouched")
            self.assertEqual(original, configs["net11.0"].read_bytes())
            source_config = (root / project).parent / "xunit.runner.json"
            source_config.write_bytes(original)
            with self.assertRaisesRegex(PIPE.PipelineError, "source runner configuration"):
                with PIPE.complete_xunit_vstest_configuration(root, project,
                        {"TargetFrameworks": "", "TargetPath": str(source_config.parent / "Probe.dll")}):
                    self.fail("source configuration must remain untouched")
            self.assertEqual(original, source_config.read_bytes())
            # Escaping output configs: a symlink to a repository source config, a
            # symlink outside the repository, and an output directory outside it.
            outside = tempfile.TemporaryDirectory(prefix="ci-outside-config-")
            self.addCleanup(outside.cleanup)
            outside_config = Path(outside.name) / "xunit.runner.json"
            outside_config.write_bytes(original)
            for name, target in (("linked-source", source_config), ("linked-outside", outside_config)):
                output = root / "artifacts" / name
                output.mkdir(parents=True)
                (output / "xunit.runner.json").symlink_to(target)
                with self.subTest(case=name):
                    with self.assertRaisesRegex(PIPE.PipelineError, "refusing to override"):
                        with PIPE.complete_xunit_vstest_configuration(root, project,
                                {"TargetFrameworks": "", "TargetPath": str(output / "Probe.dll")}):
                            self.fail("escaping configuration must remain untouched")
            with self.assertRaisesRegex(PIPE.PipelineError, "refusing to override"):
                with PIPE.complete_xunit_vstest_configuration(root, project,
                        {"TargetFrameworks": "", "TargetPath": str(Path(outside.name) / "Probe.dll")}):
                    self.fail("configuration outside the repository must remain untouched")
            self.assertEqual(original, source_config.read_bytes())
            self.assertEqual(original, outside_config.read_bytes())

    def test_consumer_cli_initializes_recorded_direct_gitlinks_only(self):
        for protocol in (None, "file"):
            with (self.subTest(protocol=protocol), mock.patch.dict(os.environ),
                  mock.patch("socket.socket.bind", side_effect=AssertionError("gitlink fixture bound a socket"))):
                if protocol is None:
                    os.environ.pop("GIT_ALLOW_PROTOCOL", None)
                else:
                    os.environ["GIT_ALLOW_PROTOCOL"] = protocol
                self.check_recorded_consumer_gitlinks(lambda consumer, environment: subprocess.run(
                    [sys.executable, "-I", "-S", str(SCRIPT), "--phase", "prepare",
                     "--workspace", str(consumer), "--repository", "Example/Consumer"],
                    env=environment, text=True, capture_output=True, check=False))

    def check_recorded_consumer_gitlinks(self, prepare):
        """Exercise real Git checkouts using only temporary local bare repositories."""
        with tempfile.TemporaryDirectory(prefix="ci-gitlinks-") as temporary:
            base = Path(temporary)
            served = base / "served"
            served.mkdir()
            url = served.as_uri()
            environment = dict(os.environ, GIT_ALLOW_PROTOCOL="file")
            for key in ("CI_MODULE_ROOT", "CI_EXPECTED_SOURCE", "GITHUB_OUTPUT"):
                environment.pop(key, None)

            def git(directory, *arguments):
                result = subprocess.run(["git", *arguments], cwd=directory, text=True, env=environment,
                                        capture_output=True, check=False)
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)
                return result.stdout.strip()

            def repository(name, nested=""):
                source = base / name
                source.mkdir()
                git(source, "init", "--initial-branch=main")
                git(source, "config", "user.name", "CI fixture")
                git(source, "config", "user.email", "fixture@example.invalid")
                (source / "revision").write_text("recorded commit")
                git(source, "add", "revision")
                if nested:
                    (source / ".gitmodules").write_text(
                        '[submodule "Nested"]\n\tpath = references/Nested\n'
                        f'\turl = {url}/Nested.git\n')
                    git(source, "add", ".gitmodules")
                    git(source, "update-index", "--add", "--cacheinfo", f"160000,{nested},references/Nested")
                git(source, "commit", "-m", "test: record fixture revision")
                recorded = git(source, "rev-parse", "HEAD")
                (source / "revision").write_text("newer remote tip")
                git(source, "commit", "-am", "test: advance fixture remote")
                tip = git(source, "rev-parse", "HEAD")
                git(base, "clone", "--bare", "--no-local", str(source), str(served / (name + ".git")))
                return recorded, tip

            nested, _ = repository("Nested")
            builds, builds_tip = repository("Builds", nested)
            dependency, dependency_tip = repository("Dependency", nested)
            unused, _ = repository("Unused")
            consumer = base / "consumer"
            consumer.mkdir()
            git(consumer, "init", "--initial-branch=main")
            git(consumer, "config", "user.name", "CI fixture")
            git(consumer, "config", "user.email", "fixture@example.invalid")
            # An ambient recursive preference and update=none must not change CI's
            # explicit checkout behavior or cause a nested dependency to initialize.
            git(consumer, "config", "submodule.recurse", "true")
            entries = (("Builds", "references/Hexalith.Builds", builds),
                       ("Dependency", "references/Extra dependency", dependency),
                       ("Unused", "references/Unused", unused))
            # Like `git submodule add`, name one submodule after its spaced path.
            sections = {"Dependency": "references/Extra dependency"}
            (consumer / ".gitmodules").write_text("".join(
                f'[submodule "{sections.get(name, name)}"]\n\tpath = {path}\n\turl = {url}/{name}.git\n\tupdate = none\n'
                for name, path, _ in entries))
            (consumer / ".github").mkdir()
            document = configuration()
            document.update(buildsTag="v1.0.0", submodules=["references/Extra dependency"])
            (consumer / ".github/hexalith-ci.json").write_text(json.dumps(document))
            (consumer / "Fixture.slnx").write_text("<Solution />")
            (consumer / "global.json").write_bytes((ROOT / "global.json").read_bytes())
            git(consumer, "add", ".gitmodules", ".github", "Fixture.slnx", "global.json")
            for _, path, revision in entries:
                git(consumer, "update-index", "--add", "--cacheinfo", f"160000,{revision},{path}")
            git(consumer, "commit", "-m", "test: record consumer dependency graph")
            result = prepare(consumer, environment)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            outputs = json.loads(result.stdout.splitlines()[-1])
            self.assertEqual([path for _, path, _ in entries[:2]], json.loads(outputs["submodules"]))
            registered = git(consumer, "config", "--local", "--name-only", "--get-regexp", r"^submodule\..*\.url$")
            self.assertEqual({"submodule.Builds.url", "submodule.references/Extra dependency.url"},
                             set(registered.splitlines()))
            for (_, path, revision), tip in zip(entries[:2], (builds_tip, dependency_tip)):
                checkout = consumer / path
                self.assertTrue((checkout / ".git").is_file())
                self.assertEqual(revision, git(checkout, "rev-parse", "HEAD"))
                self.assertNotEqual(tip, revision)
                self.assertEqual("recorded commit", (checkout / "revision").read_text())
                self.assertFalse((checkout / "references/Nested/.git").exists())
                self.assertFalse((checkout / "references/Nested/revision").exists())
                nested_config = subprocess.run(["git", "config", "--local", "--get", "submodule.Nested.url"],
                                               cwd=checkout, text=True, capture_output=True, check=False)
                self.assertEqual(1, nested_config.returncode, nested_config.stdout + nested_config.stderr)
            self.assertFalse((consumer / "references/Unused/.git").exists())
            self.assertFalse((consumer / "references/Unused/revision").exists())

    def test_names_are_case_sensitive_and_ordinal(self):
        projects = ("tests/z.Tests.csproj", "test/B.Integration.Tests.csproj", "test/C.AppHost.Tests.csproj",
                    "test/D.E2E.Checks.csproj", "tests/A.Tests.csproj", "test/E.IntegrationTests.csproj",
                    "test/F.integrationtests.csproj", "test/G.e2e.Tests.csproj", "test/H.apphost.Tests.csproj",
                    "tests/a.Tests.csproj", "tests/B.Tests.csproj")
        result = PIPE.classify_projects(projects, configuration(), repository=BUILDS)
        # Lowercase markers are unit projects; ordinal order puts B before a.
        self.assertEqual(("test/F.integrationtests.csproj", "test/G.e2e.Tests.csproj", "test/H.apphost.Tests.csproj",
                          "tests/A.Tests.csproj", "tests/B.Tests.csproj", "tests/a.Tests.csproj",
                          "tests/z.Tests.csproj"), result.unit)
        self.assertEqual(tuple(sorted(set(projects) - set(result.unit))), result.integration)

    def test_only_explicit_root_declared_gitlinks_initialize_without_recursion(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared = PIPE.PreparedConfig(root, root, configuration(), "Fixture.slnx", "global.json",
                                           ("references/Builds", "references/Extra"))
            calls = []
            declared = ["references/Builds", "references/Extra", "references/Unused"]

            def command(arguments, directory, *, capture=False):
                calls.append(arguments)
                if "config" in arguments[1:3]:
                    return "".join(f"submodule.{path}.path\n{path}\0" for path in declared)
                if "ls-files" in arguments[1:3]:
                    self.assertEqual("--literal-pathspecs", arguments[1])
                    return "160000 " + "a" * 40 + " 0\t" + arguments[-1] + "\0"
                return ""

            with mock.patch.object(PIPE, "run_command", side_effect=command):
                PIPE.initialize_submodules(prepared)
            self.assertEqual(["git", "--literal-pathspecs", "-c", "protocol.file.allow=never", "-c", "submodule.recurse=false",
                              "submodule", "update", "--init", "--checkout", "--jobs=4", "--",
                              "references/Builds", "references/Extra"], calls[-1])
            self.assertFalse(any("--recursive" in call for call in calls))
            self.assertNotIn("references/Unused", calls[-1])
            invalid = PIPE.PreparedConfig(root, root, configuration(), "Fixture.slnx", "global.json", ("nested/Unknown",))
            with mock.patch.object(PIPE, "run_command", side_effect=command):
                with self.assertRaisesRegex(PIPE.PipelineError, "not declared in root"):
                    PIPE.initialize_submodules(invalid)
            # Git would silently use the last URL for a path declared twice.
            declared.append("references/Extra")
            calls.clear()
            with mock.patch.object(PIPE, "run_command", side_effect=command):
                with self.assertRaisesRegex(PIPE.PipelineError, "duplicate paths"):
                    PIPE.initialize_submodules(prepared)
            self.assertFalse(any("update" in call for call in calls))

    def test_declared_path_that_is_not_a_gitlink_is_rejected_before_update(self):
        with tempfile.TemporaryDirectory(prefix="ci-not-gitlink-") as temporary:
            root = Path(temporary)
            subprocess.run(["git", "init", "--quiet", "--initial-branch=main", str(root)], check=True)
            (root / ".gitmodules").write_text('[submodule "Regular"]\n\tpath = references/Regular\n'
                                              '\turl = https://example.invalid/Regular.git\n')
            (root / "references").mkdir()
            (root / "references/Regular").write_text("ordinary tracked file")
            subprocess.run(["git", "add", ".gitmodules", "references/Regular"], cwd=root, check=True)
            prepared = PIPE.PreparedConfig(root, root, configuration(), "Fixture.slnx", "global.json",
                                           ("references/Regular",))
            with self.assertRaisesRegex(PIPE.PipelineError, "not a direct root gitlink"):
                PIPE.initialize_submodules(prepared)
            self.assertFalse((root / ".git/modules").exists())
            # A declared directory whose only index entry is a deeper gitlink is
            # not itself a gitlink; its pathspec would initialize the unlisted child.
            with (root / ".gitmodules").open("a") as stream:
                stream.write('[submodule "Holder"]\n\tpath = references/Holder\n'
                             '\turl = https://example.invalid/Holder.git\n'
                             '[submodule "Inner"]\n\tpath = references/Holder/Inner\n'
                             '\turl = https://example.invalid/Inner.git\n')
            subprocess.run(["git", "update-index", "--add", "--cacheinfo",
                            "160000," + "a" * 40 + ",references/Holder/Inner"], cwd=root, check=True)
            prepared = PIPE.PreparedConfig(root, root, configuration(), "Fixture.slnx", "global.json",
                                           ("references/Holder",))
            with self.assertRaisesRegex(PIPE.PipelineError, "not a direct root gitlink: references/Holder"):
                PIPE.initialize_submodules(prepared)
            self.assertFalse((root / ".git/modules").exists())


class RealSdkTests(unittest.TestCase):
    """An actual SDK solution/evaluation/xUnit failure proves project boundaries."""

    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix="ci-real-sdk-")
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.root = Path(cls.temporary.name)
        subprocess.run(["git", "init", "--quiet", "--initial-branch=main", str(cls.root)], check=True)
        (cls.root / "global.json").write_bytes((ROOT / "global.json").read_bytes())
        # SDK 10 MTP evaluates via the MSBuild API and must never read these.
        # Restore/build use -noAutoResponse and must also ignore them.
        for name in ("MSBuild.rsp", "Directory.Build.rsp"):
            (cls.root / name).write_text("-invalid-poisoned-response-file-switch")
        (cls.root / ".github").mkdir()
        (cls.root / ".github/hexalith-ci.json").write_text(json.dumps(configuration("solution space/Fixture.slnx")))
        catalog = ET.parse(ROOT / "Props/Directory.Packages.props")
        versions = {item.attrib["Include"]: item.attrib["Version"] for item in catalog.iter("PackageVersion")}
        cls.runner_configuration = json.dumps({"stopOnFail": True, "parallelizeTestCollections": False,
                                                "culture": "fr-FR"}).encode()
        paths = []
        for name in ("A.Tests", "Z.Tests", "Fixture.IntegrationTests", "Ordinary"):
            directory = cls.root / "test dir" / name
            directory.mkdir(parents=True)
            for response_file in ("MSBuild.rsp", "Directory.Build.rsp"):
                (directory / response_file).write_text("-invalid-poisoned-response-file-switch")
            project = directory / (name + ".csproj")
            properties = "<TargetFramework>net11.0</TargetFramework>"
            references = ""
            if name != "Ordinary":
                properties += '''<OutputType>Exe</OutputType>
<UseHexalithProjectReferences Condition="'$(UseHexalithProjectReferences)' == ''">true</UseHexalithProjectReferences>
<IsTestProject Condition="'$(UseHexalithProjectReferences)' == 'false'">true</IsTestProject>
<IsTestProject Condition="'$(UseHexalithProjectReferences)' != 'false'">false</IsTestProject>'''
                references = '<ItemGroup Condition="\'$(UseHexalithProjectReferences)\' == \'false\'">' + ''.join(
                    f'<PackageReference Include="{package}" Version="{versions[package]}" />'
                    for package in ("xunit.v3", "xunit.runner.visualstudio", "Microsoft.NET.Test.Sdk")) + '''</ItemGroup>
<ItemGroup Condition="'$(UseHexalithProjectReferences)' != 'false'">
  <ProjectReference Include="../../source-mode/Unavailable.Source.csproj" />
</ItemGroup>
<ItemGroup><Content Include="xunit.runner.json" CopyToOutputDirectory="Always" /></ItemGroup>'''
                (directory / "xunit.runner.json").write_bytes(cls.runner_configuration)
                body = '''using Xunit;
public sealed class ProbeTests
{
    [Fact]
    public void FailingTestCompletes()
    {
        System.IO.File.AppendAllText(System.Environment.GetEnvironmentVariable("CI_TEST_MARKER")!, "NAME:first:" + System.Globalization.CultureInfo.CurrentCulture.Name + "\\n");
        FAIL
    }
    [Fact]
    public void PassingTestCompletes()
    {
        System.IO.File.AppendAllText(System.Environment.GetEnvironmentVariable("CI_TEST_MARKER")!, "NAME:second:" + System.Globalization.CultureInfo.CurrentCulture.Name + "\\n");
    }
    [Fact]
    public void AnotherFailingTestCompletes()
    {
        System.IO.File.AppendAllText(System.Environment.GetEnvironmentVariable("CI_TEST_MARKER")!, "NAME:third:" + System.Globalization.CultureInfo.CurrentCulture.Name + "\\n");
        FAIL
    }
}
'''.replace("NAME", name).replace("FAIL", 'Assert.Fail("intentional product failure");' if name == "A.Tests" else "")
                if name == "Z.Tests":
                    body = body.replace("public sealed class ProbeTests\n{", 'public sealed class ProbeTests\n{\n    [Fact(Skip = "intentional policy qualification")] public void SkippedTest() { }')
                (directory / "ProbeTests.cs").write_text(body)
            project.write_text(f'<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup>{properties}</PropertyGroup>{references}</Project>')
            paths.append(project.relative_to(cls.root).as_posix())
        solution = cls.root / "solution space/Fixture.slnx"
        solution.parent.mkdir()
        solution.write_text('<Solution><Folder Name="/Nested/">' + ''.join(f'<Project Path="../{path}" />' for path in paths) + '</Folder></Solution>')
        source_project = cls.root / "source-mode/Unavailable.Source.csproj"
        source_project.parent.mkdir()
        source_project.write_text('''<Project Sdk="Microsoft.NET.Sdk">
<PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup>
<Target Name="RejectSourceModeRestore" BeforeTargets="_GenerateRestoreGraphProjectEntry">
  <Error Text="Unavailable.Source.csproj must never be restored in package mode" />
</Target>
</Project>''')
        cls.prepared = PIPE.prepare_config(cls.root, repository=BUILDS)
        PIPE.restore_and_build(cls.prepared)
        # A genuine VSTest fixture uses xUnit's MTP-off variant. SDK 10 rejects
        # VSTest for applications that import the MTP package's targets.
        cls.vstest_root = cls.root / "vstest"
        files = ["global.json", ".github/hexalith-ci.json", "solution space/Fixture.slnx",
                 "source-mode/Unavailable.Source.csproj", "MSBuild.rsp", "Directory.Build.rsp"]
        for project in paths:
            files.extend((project, str(Path(project).parent / "MSBuild.rsp"),
                          str(Path(project).parent / "Directory.Build.rsp")))
            if "Ordinary" not in project:
                files.extend((str(Path(project).parent / "ProbeTests.cs"),
                              str(Path(project).parent / "xunit.runner.json")))
        for relative in files:
            target = cls.vstest_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((cls.root / relative).read_bytes())
            if target.suffix == ".csproj":
                target.write_text(target.read_text().replace('Include="xunit.v3"', 'Include="xunit.v3.mtp-off"'))
        global_json = json.loads((cls.vstest_root / "global.json").read_text())
        global_json["test"]["runner"] = "VSTest"
        (cls.vstest_root / "global.json").write_text(json.dumps(global_json))
        cls.vstest_prepared = PIPE.prepare_config(cls.vstest_root, repository=BUILDS)
        PIPE.restore_and_build(cls.vstest_prepared)
        # Treat the source runner configuration as tracked product data. Runtime
        # overrides must touch only untracked evaluated build-output copies.
        subprocess.run(["git", "add", "--", "test dir/A.Tests/xunit.runner.json",
                        "vstest/test dir/A.Tests/xunit.runner.json"], cwd=cls.root, check=True)

    def test_package_mode_controls_restore_build_and_evaluated_test_identity(self):
        flags = [flag for flag in (*EXPECTED_ENGINE_FLAGS, *EXPECTED_PROPERTIES)
                 if flag != "-p:UseHexalithProjectReferences=false"]
        try:
            for phase in ("build", "restore"):
                with self.subTest(phase=phase):
                    result = subprocess.run(["dotnet", phase, "solution space/Fixture.slnx",
                                             *(["--no-restore"] if phase == "build" else []), *flags],
                                            cwd=self.root, text=True, capture_output=True, check=False)
                    self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
                    self.assertIn("Unavailable.Source.csproj", result.stdout + result.stderr)
            result = subprocess.run(["dotnet", "msbuild", "test dir/A.Tests/A.Tests.csproj", "-nologo",
                                     "-getProperty:IsTestProject", *flags], cwd=self.root,
                                    text=True, capture_output=True, check=False)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertEqual("false", result.stdout.strip())
        finally:
            # A rejected source-mode restore can update obj state. Restore the
            # valid package branch before the execution/discovery regressions.
            PIPE.restore_and_build(self.prepared)

    def test_real_solution_membership_and_evaluated_is_test_project(self):
        projects = PIPE.discover_test_projects(self.root, "solution space/Fixture.slnx")
        self.assertEqual(("test dir/A.Tests/A.Tests.csproj", "test dir/Fixture.IntegrationTests/Fixture.IntegrationTests.csproj",
                          "test dir/Z.Tests/Z.Tests.csproj"), projects)
        classified = PIPE.classify_projects(projects, self.prepared.document, repository=BUILDS)
        self.assertEqual(("test dir/A.Tests/A.Tests.csproj", "test dir/Z.Tests/Z.Tests.csproj"), classified.unit)
        self.assertEqual(("test dir/Fixture.IntegrationTests/Fixture.IntegrationTests.csproj",), classified.integration)

    def test_real_failing_project_overrides_stop_on_fail_for_both_runners(self):
        for prepared in (self.prepared, self.vstest_prepared):
            with self.subTest(runner=PIPE.test_runner(prepared.root)):
                marker = prepared.root / "completed-tests"
                with mock.patch.dict(os.environ, {"CI_TEST_MARKER": str(marker)}):
                    with self.assertRaises(PIPE.PipelineError) as caught:
                        PIPE.run_unit_tests(prepared, repository=BUILDS)
                self.assertGreater(caught.exception.returncode, 0)
                # Each test runs exactly once; none is cancelled or repeated.
                self.assertEqual(["A.Tests:first:fr-FR", "A.Tests:second:fr-FR", "A.Tests:third:fr-FR"],
                                 sorted(marker.read_text().splitlines()))
                for path in (prepared.root / "test dir/A.Tests/xunit.runner.json",
                             prepared.root / "test dir/A.Tests/bin/Release/net11.0/xunit.runner.json"):
                    self.assertEqual(self.runner_configuration, path.read_bytes())

    def test_real_mtp_fail_skips_finishes_the_entire_project(self):
        project = "test dir/Z.Tests/Z.Tests.csproj"
        marker = self.root / "skip-completed-tests"
        with mock.patch.dict(os.environ, {"CI_TEST_MARKER": str(marker)}):
            with self.assertRaises(PIPE.PipelineError):
                PIPE.execute_test_projects(self.root, (project,), runner="Microsoft.Testing.Platform", stage="Qualification",
                                           minimum_expected_tests={project: 3}, fail_skips=True)
            self.assertEqual(3, len(marker.read_text().splitlines()))

    def test_real_mtp_count_boundary_finishes_project_and_stops_successor(self):
        project = "test dir/Fixture.IntegrationTests/Fixture.IntegrationTests.csproj"
        marker = self.root / "floor-completed-tests"
        with mock.patch.dict(os.environ, {"CI_TEST_MARKER": str(marker)}):
            PIPE.execute_test_projects(self.root, (project,), runner="Microsoft.Testing.Platform", stage="Qualification",
                                       minimum_expected_tests={project: 3}, fail_skips=True)
            self.assertEqual(3, len(marker.read_text().splitlines()))
            marker.unlink()
            with self.assertRaises(PIPE.PipelineError):
                PIPE.execute_test_projects(self.root, (project, "test dir/Z.Tests/Z.Tests.csproj"),
                                           runner="Microsoft.Testing.Platform", stage="Qualification",
                                           minimum_expected_tests={project: 4}, fail_skips=True)
            self.assertEqual(3, len(marker.read_text().splitlines()))

    def test_real_integration_override_completes_failing_project_for_both_runners(self):
        from dataclasses import replace

        for prepared in (self.prepared, self.vstest_prepared):
            with self.subTest(runner=PIPE.test_runner(prepared.root)):
                marker = prepared.root / "integration-completed-tests"
                document = dict(prepared.document, tests={"integration": ["test dir/A.Tests/A.Tests.csproj",
                                                                        "test dir/Z.Tests/Z.Tests.csproj"],
                                                       "exclude": {}, "minimumExpectedTests": {}, "failSkips": False})
                with mock.patch.dict(os.environ, {"CI_TEST_MARKER": str(marker)}):
                    with self.assertRaises(PIPE.PipelineError) as caught:
                        PIPE.run_integration_tests(replace(prepared, document=document), repository=BUILDS)
                self.assertGreater(caught.exception.returncode, 0)
                self.assertEqual(["A.Tests:first:fr-FR", "A.Tests:second:fr-FR", "A.Tests:third:fr-FR"],
                                 sorted(marker.read_text().splitlines()))
                self.assertEqual(self.runner_configuration,
                                 (prepared.root / "test dir/A.Tests/bin/Release/net11.0/xunit.runner.json").read_bytes())


class SinglePropertySdkTests(unittest.TestCase):
    def test_real_sdk_single_property_values_remain_strings(self):
        with tempfile.TemporaryDirectory(prefix="ci-single-property-") as directory:
            root = Path(directory)
            (root / "global.json").write_bytes((ROOT / "global.json").read_bytes())
            (root / "Fixture.csproj").write_text('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup>'
                '<TargetFramework>net11.0</TargetFramework><PackageId>123</PackageId>'
                '<IsPackable>true</IsPackable></PropertyGroup></Project>')
            for name, expected in (("PackageId", "123"), ("IsPackable", "true"),
                                   ("TargetFramework", "net11.0"), ("MissingProperty", "")):
                with self.subTest(property=name):
                    self.assertEqual({name: expected}, PIPE.evaluated_properties(root, "Fixture.csproj",
                        properties=(name,)))

    def test_real_mtp_reports_collect_fresh_trx_and_product_coverage(self):
        with tempfile.TemporaryDirectory(prefix="ci-real-reports-") as directory:
            root = Path(directory)
            (root / "global.json").write_bytes((ROOT / "global.json").read_bytes())
            versions = {item.attrib["Include"]: item.attrib["Version"]
                        for item in ET.parse(ROOT / "Props/Directory.Packages.props").iter("PackageVersion")}
            library = root / "src/Product"
            library.mkdir(parents=True)
            (library / "Product.csproj").write_text('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>')
            (library / "Target.cs").write_text('''public static class Target
{
    public static int Select(bool value)
    {
        if (value)
        {
            return 1;
        }
        return 0;
    }
}
''')
            tests = root / "test/Product.Tests"
            tests.mkdir(parents=True)
            (tests / "Product.Tests.csproj").write_text('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net11.0</TargetFramework><OutputType>Exe</OutputType><IsTestProject>true</IsTestProject></PropertyGroup><ItemGroup>'
                + ''.join(f'<PackageReference Include="{package}" Version="{versions[package]}" />'
                          for package in ("xunit.v3", "Microsoft.Testing.Extensions.CodeCoverage"))
                + '<ProjectReference Include="../../src/Product/Product.csproj" /></ItemGroup></Project>')
            (tests / "Tests.cs").write_text('using Xunit; public sealed class Tests { [Fact] public void BothBranches() { Assert.Equal(1, Target.Select(true)); Assert.Equal(0, Target.Select(false)); } }')
            (root / "Fixture.slnx").write_text('<Solution><Project Path="src/Product/Product.csproj" /><Project Path="test/Product.Tests/Product.Tests.csproj" /></Solution>')
            (root / ".github").mkdir()
            document = configuration()
            project = "test/Product.Tests/Product.Tests.csproj"
            document["tests"]["reports"] = {"trx": True, "coverage": {
                "projects": [project], "lineScope": ["src/Product/"], "minimumLine": 80,
                "lineComparison": "greater-than", "branchTargets": ["src/Product/Target.cs"], "minimumBranch": 100}}
            (root / ".github/hexalith-ci.json").write_text(json.dumps(document))
            prepared = PIPE.prepare_config(root, repository=BUILDS)
            PIPE.restore_and_build(prepared)
            PIPE.run_unit_tests(prepared, repository=BUILDS)
            PIPE.run_integration_tests(prepared, repository=BUILDS)
            manifest = PIPE.ci_reports.stage_manifest(root, "Unit", document["tests"]["reports"])
            self.assertEqual(project, manifest["results"][0]["project"])
            self.assertEqual(2, len(manifest["results"][0]["paths"]))


class NuGetTrustPolicyTests(unittest.TestCase):
    """The real trusted config rejects unsigned and unmapped packages."""

    PACKAGE = "Hexalith.Ci.Unsigned.Probe"

    def derived_config(self, root: Path, name: str, *, mapped: bool, signatures: bool) -> Path:
        # Each variant changes exactly one control of the real config, so
        # relaxing that control in NuGet.ci.Config changes the outcome.
        tree = ET.parse(PIPE.NUGET_CONFIG)
        document = tree.getroot()
        ET.SubElement(document.find("packageSources"), "add", key="probe", value=str(root / "feed"))
        if mapped:
            source = ET.SubElement(document.find("packageSourceMapping"), "packageSource", key="probe")
            ET.SubElement(source, "package", pattern=self.PACKAGE)
        if not signatures:
            settings = document.find("config")
            for item in list(settings):
                if item.get("key") == "signatureValidationMode":
                    settings.remove(item)
        path = root / f"{name}.config"
        tree.write(path, encoding="utf-8", xml_declaration=True)
        return path

    def test_unsigned_local_package_is_rejected_by_signature_and_source_mapping(self):
        with tempfile.TemporaryDirectory(prefix="ci-nuget-trust-") as temporary:
            root = Path(temporary)
            (root / "global.json").write_bytes((ROOT / "global.json").read_bytes())
            (root / "Probe").mkdir()
            (root / "Probe/Probe.csproj").write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net11.0</TargetFramework>'
                f'<PackageId>{self.PACKAGE}</PackageId><Version>1.0.0</Version><Authors>CI</Authors>'
                '<Description>Unsigned trust probe</Description></PropertyGroup></Project>')
            (root / "Probe/Marker.cs").write_text("namespace Probe;\npublic static class Marker { }\n")
            result = subprocess.run(["dotnet", "pack", "Probe/Probe.csproj", "-o", "feed",
                                     f"-p:RestorePackagesPath={root / 'packages-pack'}", *PIPE.build_flags()],
                                    cwd=root, text=True, capture_output=True, check=False)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            (root / "Consumer").mkdir()
            (root / "Consumer/Consumer.csproj").write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net11.0</TargetFramework>'
                f'</PropertyGroup><ItemGroup><PackageReference Include="{self.PACKAGE}" Version="1.0.0" />'
                '</ItemGroup></Project>')
            cases = (("signed", True, True, "NU3004"), ("control", True, False, None),
                     ("unmapped", False, False, "NU1101"))
            for name, mapped, signatures, error in cases:
                with self.subTest(policy=name):
                    config = self.derived_config(root, name, mapped=mapped, signatures=signatures)
                    # A fresh package folder forces source selection and signature verification.
                    result = subprocess.run(["dotnet", "restore", "Consumer/Consumer.csproj",
                                             f"-p:RestorePackagesPath={root / ('packages-' + name)}",
                                             *PIPE.build_flags(config)],
                                            cwd=root, text=True, capture_output=True, check=False)
                    output = result.stdout + result.stderr
                    if error is None:
                        self.assertEqual(0, result.returncode, output)
                    else:
                        self.assertNotEqual(0, result.returncode, output)
                        self.assertIn(error, output)


class PerformanceOptimizationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ci-perf-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.document = configuration()
        self.document["tests"]["failSkips"] = True
        self.document["tests"]["minimumExpectedTests"] = {"test/A.Tests.csproj": 1}
        self.data = {"projects": {"test/A.Tests.csproj": True, "test/B.Tests.csproj": True,
                                  "test/Z.Tests.csproj": True, "src/Core.csproj": False}, "xunit": True}
        for project in self.data["projects"]:
            path = self.root / project
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("<Project />", encoding="utf-8")
        (self.root / "Fixture.slnx").write_text("<Solution />", encoding="utf-8")
        (self.root / "global.json").write_text(json.dumps({"sdk": {"version": "11.0.100"},
                                                           "test": {"runner": "Microsoft.Testing.Platform"}}))
        (self.root / ".github").mkdir()
        (self.root / ".github/hexalith-ci.json").write_text(json.dumps(self.document))
        (self.root / "fake-sdk.json").write_text(json.dumps(self.data))
        self.bin = self.root / "sdk"
        self.bin.mkdir()
        fake = self.bin / "dotnet"
        fake.write_text(f"#!{sys.executable}\n" + FAKE_DOTNET, encoding="utf-8")
        fake.chmod(0o755)
        self.environment = dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ.get("PATH", ""))

    def test_evaluation_cache_evaluates_each_project_once_across_unit_stage(self):
        prepared = PIPE.prepare_config(self.root, repository=BUILDS)
        with mock.patch.dict(os.environ, self.environment):
            PIPE.run_unit_tests(prepared, repository=BUILDS)
        commands = [json.loads(line) for line in (self.root / "commands.jsonl").read_text().splitlines()]
        msbuild_projects = [cmd[1] for cmd in commands if cmd[0] == "msbuild"]
        # Each project in the solution must be evaluated exactly once across discovery, policy and execution.
        self.assertEqual(sorted(self.data["projects"]), sorted(msbuild_projects))

    def test_parallel_execute_test_projects_runs_concurrently_and_reports_deterministic_first_failure(self):
        barrier = threading.Barrier(2, timeout=5)
        started = []
        lock = threading.Lock()
        props = {"IsTestProject": "true", "TargetFramework": "net11.0", "TargetFrameworks": "",
                 "IsCrossTargetingBuild": "", "XunitTestProject": "true", "TargetPath": str(self.root / "a.dll")}

        def fake_run(arguments, root, *, capture=False, timeout=None):
            project = arguments[3]
            with lock:
                started.append(project)
            if project in ("test/A.Tests.csproj", "test/B.Tests.csproj"):
                barrier.wait()
            if project == "test/A.Tests.csproj":
                raise PIPE.PipelineError("A failed", 21)
            if project == "test/B.Tests.csproj":
                raise PIPE.PipelineError("B failed", 22)
            return f"passed {project}\n"

        with (mock.patch.object(PIPE, "evaluated_properties", return_value=props),
              mock.patch.object(PIPE, "run_command", side_effect=fake_run)):
            with self.assertRaises(PIPE.PipelineError) as raised:
                PIPE.execute_test_projects(
                    self.root,
                    ("test/Z.Tests.csproj", "test/B.Tests.csproj", "test/A.Tests.csproj"),
                    runner="Microsoft.Testing.Platform",
                    stage="Unit",
                    parallel=True,
                    max_workers=2,
                )
        # Deterministic sorted-order failure wins even under parallel execution.
        self.assertEqual(21, raised.exception.returncode)
        self.assertIn("test/A.Tests.csproj", started)
        self.assertIn("test/B.Tests.csproj", started)


if __name__ == "__main__":
    unittest.main()
