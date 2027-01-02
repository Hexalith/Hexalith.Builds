"""Behavioral and contract tests for shared secretless SonarQube Cloud analysis."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ci_sonar as sonar


SHA = "a" * 40
OTHER_SHA = "b" * 40
ORG = "hexalith-a"
PROJECT_KEY = "Hexalith_Hexalith.Example"
REPO = "Hexalith/Hexalith.Example"
BUILDS_REPO = "Hexalith/Hexalith.Builds"
RUN_URL = "https://github.com/Hexalith/Hexalith.Example/actions/runs/123456789"
TOKEN = "sqt_ephemeral_oidc_test_token_value_987654"
VALID_COBERTURA = (
    '<coverage><packages><package><classes>'
    '<class filename="src/Example/Service.cs"><lines>'
    '<line number="10" hits="1" branch="false" />'
    '<line number="11" hits="0" branch="false" />'
    '</lines></class></classes></package></packages></coverage>'
)


def make_workspace(root: Path, *, runner: str = "Microsoft.Testing.Platform") -> Path:
    workspace = root / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "Example.slnx").write_text("<Solution />\n", encoding="utf-8")
    (workspace / "global.json").write_text(
        json.dumps({"sdk": {"version": "11.0.101"}, "test": {"runner": runner}}),
        encoding="utf-8",
    )
    (workspace / "src/Example").mkdir(parents=True, exist_ok=True)
    (workspace / "src/Example/Example.csproj").write_text("<Project />\n", encoding="utf-8")
    (workspace / "test/Example.Tests").mkdir(parents=True, exist_ok=True)
    (workspace / "test/Example.Tests/Example.Tests.csproj").write_text("<Project />\n", encoding="utf-8")
    (workspace / "test/Example.IntegrationTests").mkdir(parents=True, exist_ok=True)
    (workspace / "test/Example.IntegrationTests/Example.IntegrationTests.csproj").write_text(
        "<Project />\n", encoding="utf-8",
    )
    return workspace


def write_clean_conf(workspace: Path) -> Path:
    conf = workspace / ".sonarqube" / "conf"
    conf.mkdir(parents=True, exist_ok=True)
    config_file = conf / "SonarQubeAnalysisConfig.xml"
    config_file.write_text(
        '<AnalysisConfig><LocalSettings>'
        '<Property Name="sonar.organization">hexalith-a</Property>'
        '<Property Name="sonar.qualitygate.wait">false</Property>'
        '</LocalSettings></AnalysisConfig>\n',
        encoding="utf-8",
    )
    return config_file


def write_report_task(workspace: Path, *, project_key: str = PROJECT_KEY,
                      organization: str = ORG, ce_task_id: str = "AZtask12345",
                      base_url: str = "https://sonarcloud.io") -> Path:
    report_path = workspace / ".sonarqube" / "out" / ".sonar" / "report-task.txt"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        f"organization={organization}\n"
        f"projectKey={project_key}\n"
        f"serverUrl={base_url}\n"
        f"dashboardUrl={base_url}/dashboard?id={project_key}\n"
        f"ceTaskId={ce_task_id}\n"
        f"ceTaskUrl={base_url}/api/ce/task?id={ce_task_id}\n",
        encoding="utf-8",
    )
    return report_path


class SonarGateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ci-sonar-gate-")
        self.addCleanup(self.temporary.cleanup)
        self.summary = Path(self.temporary.name) / "summary.md"

    def gate(self, **overrides):
        params = {
            "repository": REPO,
            "event_name": "push",
            "ref": "refs/heads/main",
            "sha": SHA,
            "is_fork": False,
            "enabled": True,
            "module_root": "",
            "organization": ORG,
            "project_key": PROJECT_KEY,
            "solution": "Example.slnx",
            "sonar_region": "",
            "job_timeout_minutes": 45,
            "run_url": RUN_URL,
            "summary_path": self.summary,
        }
        params.update(overrides)
        return sonar.evaluate_gate(**params)

    def test_trusted_main_push_passes_gate_and_maps_regions(self):
        for region_input, expected_auth in (("", "eu"), ("eu", "eu"), ("US", "us"), ("au", "au")):
            with self.subTest(region=region_input):
                decision = self.gate(sonar_region=region_input)
                self.assertTrue(decision.run)
                self.assertEqual(expected_auth, decision.auth_region)
        self.assertFalse(self.summary.exists())

    def test_fork_non_main_non_push_disabled_and_builds_module_root_skip_safely(self):
        cases = (
            ("fork", {"is_fork": True}, "fork repository"),
            ("fork-string", {"is_fork": "true"}, "fork repository"),
            ("pull_request", {"event_name": "pull_request", "ref": "refs/pull/42/merge"}, "non-main or non-push"),
            ("workflow_dispatch", {"event_name": "workflow_dispatch"}, "non-main or non-push"),
            ("feature-branch", {"ref": "refs/heads/feat/sonar"}, "non-main or non-push"),
            ("disabled-bool", {"enabled": False}, "enabled=false"),
            ("disabled-str", {"enabled": "false"}, "enabled=false"),
            (
                "builds-module-root",
                {"repository": BUILDS_REPO, "module_root": "Samples/Hexalith.Sample"},
                "module-root",
            ),
        )
        for label, overrides, expected_phrase in cases:
            with self.subTest(case=label):
                self.summary.unlink(missing_ok=True)
                decision = self.gate(**overrides)
                self.assertFalse(decision.run)
                summary_text = self.summary.read_text(encoding="utf-8")
                self.assertIn("non-credit", summary_text)
                self.assertIn(expected_phrase, summary_text)

    def test_module_root_outside_builds_is_rejected_fail_closed(self):
        with self.assertRaisesRegex(sonar.SonarError, "rejected outside Hexalith/Hexalith.Builds"):
            self.gate(repository=REPO, module_root="Samples/Hexalith.Sample")

    def test_invalid_project_key_organization_solution_or_region_fails_closed(self):
        for label, overrides, pattern in (
            ("missing-prefix", {"project_key": "OtherOrg_Repo"}, "project-key"),
            ("spaces-in-key", {"project_key": "Hexalith_Bad Key"}, "project-key"),
            ("empty-suffix", {"project_key": "Hexalith_"}, "project-key"),
            ("bad-org", {"organization": "bad org/path"}, "organization"),
            ("non-slnx", {"solution": "Example.sln"}, r"\.slnx"),
            ("traversal-solution", {"solution": "../Example.slnx"}, "solution"),
            ("bad-region", {"sonar_region": "ap-south"}, "sonar-region"),
            ("bad-sha", {"sha": "not-a-sha"}, "40-character"),
        ):
            with self.subTest(case=label):
                with self.assertRaisesRegex(sonar.SonarError, pattern):
                    self.gate(**overrides)


class SonarIdentityAndDedupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ci-sonar-preflight-")
        self.addCleanup(self.temporary.cleanup)
        self.summary = Path(self.temporary.name) / "summary.md"

    def test_project_or_organization_or_region_mismatch_fails_closed(self):
        api_calls = []

        def api_get(url, token):
            api_calls.append(url)
            return {"analyses": []}

        cases = (
            ("org-mismatch", {"auth_organization": "wrong-org"}, "organization mismatch"),
            ("project-mismatch", {"auth_project_key": "Hexalith_Other"}, "project-key mismatch"),
            ("empty-auth-org", {"auth_organization": ""}, "organization mismatch"),
            ("region-mismatch", {"sonar_region": "us", "auth_region": ""}, "sonar-region mismatch"),
        )
        for label, overrides, pattern in cases:
            with self.subTest(case=label):
                params = {
                    "declared_organization": ORG,
                    "declared_project_key": PROJECT_KEY,
                    "sonar_region": "",
                    "sha": SHA,
                    "auth_organization": ORG,
                    "auth_project_key": PROJECT_KEY,
                    "auth_region": "",
                    "token": TOKEN,
                    "run_url": RUN_URL,
                    "summary_path": self.summary,
                    "api_get": api_get,
                }
                params.update(overrides)
                with self.assertRaisesRegex(sonar.SonarError, pattern):
                    sonar.run_preflight(**params)
        self.assertEqual([], api_calls)

    def test_retry_same_sha_deduplicates_without_rescanning(self):
        requests = []

        def api_get(url, token):
            self.assertEqual(TOKEN, token)
            requests.append(url)
            if "/api/project_analyses/search" in url:
                return {
                    "analyses": [
                        {"key": "analysis-old", "revision": OTHER_SHA},
                        {"key": "analysis-match", "revision": SHA.upper()},
                    ]
                }
            if "/api/qualitygates/project_status" in url:
                return {"projectStatus": {"status": "OK"}}
            if "/api/measures/component" in url:
                return {"component": {"measures": [{"metric": "coverage", "value": "88.4"}]}}
            raise AssertionError(f"unexpected URL: {url}")

        decision = sonar.run_preflight(
            declared_organization=ORG,
            declared_project_key=PROJECT_KEY,
            sonar_region="",
            sha=SHA,
            auth_organization=ORG,
            auth_project_key=PROJECT_KEY,
            auth_region="",
            token=TOKEN,
            run_url=RUN_URL,
            summary_path=self.summary,
            api_get=api_get,
        )
        self.assertFalse(decision.run)
        self.assertEqual("analysis-match", decision.existing_analysis_id)
        summary_text = self.summary.read_text(encoding="utf-8")
        self.assertIn("deduplicated", summary_text.lower())
        self.assertIn(SHA, summary_text)
        self.assertIn(RUN_URL, summary_text)
        self.assertIn("https://sonarcloud.io/dashboard?id=Hexalith_Hexalith.Example", summary_text)
        self.assertIn("88.4%", summary_text)

    def test_preflight_allows_scan_when_sha_not_yet_analyzed(self):
        def api_get(url, token):
            self.assertIn("branch=main", url)
            return {"analyses": [{"key": "analysis-old", "revision": OTHER_SHA}]}

        decision = sonar.run_preflight(
            declared_organization=ORG,
            declared_project_key=PROJECT_KEY,
            sonar_region="",
            sha=SHA,
            auth_organization=ORG,
            auth_project_key=PROJECT_KEY,
            auth_region="",
            token=TOKEN,
            run_url=RUN_URL,
            summary_path=self.summary,
            api_get=api_get,
        )
        self.assertTrue(decision.run)
        self.assertIsNone(decision.existing_analysis_id)


class SonarIsolationAndExecutionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ci-sonar-exec-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.workspace = make_workspace(self.root)
        self.summary = self.root / "summary.md"
        self.tool = self.root / "dotnet-sonarscanner"
        self.tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.tool.chmod(0o755)

    def test_child_env_scrubbing_removes_credentials_and_preserves_system_root(self):
        dirty = {
            "PATH": "/usr/bin",
            "SystemRoot": "C:\\Windows",
            "SONAR_TOKEN": TOKEN,
            "SONARQUBE_SCANNER_PARAMS": json.dumps({"sonar.token": TOKEN}),
            "GITHUB_TOKEN": "ghs_secret_github_token",
            "GH_TOKEN": "ghp_secret_cli_token",
            "ACTIONS_ID_TOKEN_REQUEST_URL": "https://oidc.example.invalid/token",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "oidc_bearer_secret",
            "actions_id_token_request_extra": "oidc_extra_secret",
            "DOTNET_ROOT": "/usr/share/dotnet",
        }
        cleaned = sonar.scrub_child_env(dirty)
        self.assertEqual("C:\\Windows", cleaned["SystemRoot"])
        self.assertEqual("/usr/share/dotnet", cleaned["DOTNET_ROOT"])
        for forbidden in (
            "SONAR_TOKEN",
            "SONARQUBE_SCANNER_PARAMS",
            "GITHUB_TOKEN",
            "GH_TOKEN",
            "ACTIONS_ID_TOKEN_REQUEST_URL",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
            "actions_id_token_request_extra",
        ):
            self.assertNotIn(forbidden, cleaned)

        scanner_env = sonar.scanner_subprocess_env(TOKEN, dirty)
        self.assertEqual(TOKEN, scanner_env["SONAR_TOKEN"])
        self.assertEqual({"sonar.token": TOKEN}, json.loads(scanner_env["SONARQUBE_SCANNER_PARAMS"]))
        self.assertEqual("C:\\Windows", scanner_env["SystemRoot"])
        self.assertNotIn("GITHUB_TOKEN", scanner_env)
        self.assertNotIn("ACTIONS_ID_TOKEN_REQUEST_URL", scanner_env)
        self.assertNotIn("ACTIONS_ID_TOKEN_REQUEST_TOKEN", scanner_env)

    def test_begin_uses_env_only_token_honors_allowlisted_properties_and_checks_conf(self):
        (self.workspace / ".sonarcloud.properties").write_text(
            "# comment\n"
            "sonar.exclusions=evidence/**,_bmad-output/**\n"
            "sonar.token=malicious-override\n"
            "sonar.host.url=https://evil.example.invalid\n",
            encoding="utf-8",
        )
        observed = []

        def fake_runner(arguments, cwd, *, env, capture=False, timeout=None, secret=""):
            observed.append((list(arguments), dict(env)))
            write_clean_conf(self.workspace)
            return ""

        coverage_rel = sonar.run_scanner_begin(
            self.workspace,
            tool_path=self.tool,
            organization=ORG,
            project_key=PROJECT_KEY,
            sonar_region="",
            token=TOKEN,
            env={
                "PATH": "/usr/bin",
                "GITHUB_TOKEN": "ghs_secret",
                "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "oidc_secret",
            },
            runner_fn=fake_runner,
        )
        self.assertEqual("TestResults/sonar-coverage", coverage_rel)
        self.assertEqual(1, len(observed))
        argv, env = observed[0]
        self.assertEqual("begin", argv[1])
        self.assertIn(f"/k:{PROJECT_KEY}", argv)
        self.assertIn(f"/o:{ORG}", argv)
        self.assertIn("/d:sonar.qualitygate.wait=false", argv)
        self.assertIn("/d:sonar.cs.cobertura.reportsPaths=TestResults/sonar-coverage/**/coverage.cobertura.xml", argv)
        self.assertIn("/d:sonar.exclusions=evidence/**,_bmad-output/**", argv)
        self.assertFalse(any("sonar.token" in arg.lower() or TOKEN in arg for arg in argv))
        self.assertFalse(any("sonar.host.url" in arg.lower() for arg in argv))
        self.assertFalse(any("sonar.region" in arg.lower() for arg in argv))
        self.assertEqual(TOKEN, env["SONAR_TOKEN"])
        self.assertEqual({"sonar.token": TOKEN}, json.loads(env["SONARQUBE_SCANNER_PARAMS"]))
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertNotIn("ACTIONS_ID_TOKEN_REQUEST_TOKEN", env)

    def test_token_in_sonarqube_conf_guard_rejects_raw_base64_and_property_leaks(self):
        cases = (
            ("raw-token", "extra.txt", f"leaked={TOKEN}".encode("utf-8")),
            ("base64-token", "extra.txt", base64.b64encode(TOKEN.encode("utf-8"))),
            ("basic-base64-token", "extra.txt", base64.b64encode((TOKEN + ":").encode("utf-8"))),
            (
                "xml-property",
                "SonarQubeAnalysisConfig.xml",
                b'<AnalysisConfig><LocalSettings><Property Name="sonar.token">anything</Property></LocalSettings></AnalysisConfig>',
            ),
        )
        for label, filename, payload in cases:
            with self.subTest(case=label):
                conf_dir = self.workspace / ".sonarqube" / "conf"
                if conf_dir.exists():
                    for child in conf_dir.rglob("*"):
                        if child.is_file():
                            child.unlink()
                write_clean_conf(self.workspace)
                (conf_dir / filename).write_bytes(payload)
                with self.assertRaises(sonar.SonarError) as ctx:
                    sonar.assert_no_token_in_sonarqube_conf(self.workspace, TOKEN)
                self.assertIn("security violation", str(ctx.exception))
                self.assertNotIn(TOKEN, str(ctx.exception))

    def test_trusted_main_flow_build_coverage_and_completed_summary(self):
        write_clean_conf(self.workspace)
        coverage_dir = self.workspace / "TestResults/sonar-coverage"
        coverage_dir.mkdir(parents=True)
        commands = []

        def fake_build_runner(arguments, cwd, *, env, capture=False, timeout=None, secret=""):
            commands.append((list(arguments), dict(env)))
            # Every build/restore/msbuild/test subprocess must have credentials scrubbed.
            for forbidden in ("SONAR_TOKEN", "SONARQUBE_SCANNER_PARAMS", "GITHUB_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN"):
                self.assertNotIn(forbidden, env)
            if arguments[:2] == ["dotnet", "sln"]:
                return (
                    "Project(s)\n"
                    "----------\n"
                    "src/Example/Example.csproj\n"
                    "test/Example.Tests/Example.Tests.csproj\n"
                    "test/Example.IntegrationTests/Example.IntegrationTests.csproj\n"
                )
            if arguments[:2] == ["dotnet", "msbuild"]:
                project = arguments[2]
                is_test = "true" if project.startswith("test/") else "false"
                return json.dumps({
                    "Properties": {
                        "IsTestProject": is_test,
                        "TargetFramework": "net11.0",
                        "TargetFrameworks": "",
                        "IsCrossTargetingBuild": "false",
                        "XunitTestProject": is_test,
                        "TargetPath": str(self.workspace / "bin/test.dll"),
                    }
                })
            if arguments[:2] == ["dotnet", "test"]:
                results_idx = arguments.index("--results-directory") + 1
                out_dir = Path(arguments[results_idx])
                (out_dir / "coverage.cobertura.xml").write_text(VALID_COBERTURA, encoding="utf-8")
                return ""
            return ""

        dirty_env = {
            "PATH": "/usr/bin",
            "SystemRoot": "C:\\Windows",
            "SONAR_TOKEN": TOKEN,
            "SONARQUBE_SCANNER_PARAMS": json.dumps({"sonar.token": TOKEN}),
            "GITHUB_TOKEN": "ghs_secret",
            "ACTIONS_ID_TOKEN_REQUEST_URL": "https://oidc.example.invalid",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "oidc_secret",
        }
        with contextlib.redirect_stdout(io.StringIO()):
            reports = sonar.run_build_and_unit_coverage(
                self.workspace,
                repository=REPO,
                solution="Example.slnx",
                coverage_rel_dir="TestResults/sonar-coverage",
                job_timeout_minutes=45,
                env=dirty_env,
                runner_fn=fake_build_runner,
            )
        self.assertEqual(1, len(reports))
        build_cmds = [argv for argv, _ in commands if argv[:2] == ["dotnet", "build"]]
        self.assertEqual(1, len(build_cmds))
        self.assertIn("-p:Configuration=Release", build_cmds[0])
        self.assertIn("-p:UseHexalithProjectReferences=false", build_cmds[0])
        self.assertIn("-p:NuGetAudit=false", build_cmds[0])
        test_cmds = [argv for argv, _ in commands if argv[:2] == ["dotnet", "test"]]
        # Only unit tests run, never IntegrationTests.
        self.assertEqual(1, len(test_cmds))
        self.assertIn("test/Example.Tests/Example.Tests.csproj", test_cmds[0])
        self.assertIn("--coverage-output-format", test_cmds[0])
        self.assertIn("cobertura", test_cmds[0])

        # Now run end phase through CE PENDING -> IN_PROGRESS -> SUCCESS.
        end_invocations = []

        def fake_end_runner(arguments, cwd, *, env, capture=False, timeout=None, secret=""):
            end_invocations.append((list(arguments), dict(env)))
            self.assertEqual([str(self.tool), "end"], arguments)
            self.assertEqual(TOKEN, env["SONAR_TOKEN"])
            self.assertEqual({"sonar.token": TOKEN}, json.loads(env["SONARQUBE_SCANNER_PARAMS"]))
            write_report_task(self.workspace)
            return ""

        ce_states = iter([
            {"task": {"id": "AZtask12345", "status": "PENDING", "componentKey": PROJECT_KEY}},
            {"task": {"id": "AZtask12345", "status": "IN_PROGRESS", "componentKey": PROJECT_KEY}},
            {"task": {"id": "AZtask12345", "status": "SUCCESS", "componentKey": PROJECT_KEY, "analysisId": "AN-999"}},
        ])

        def fake_api_get(url, token):
            self.assertEqual(TOKEN, token)
            if "/api/ce/task" in url:
                return next(ce_states)
            if "/api/qualitygates/project_status" in url:
                self.assertIn("analysisId=AN-999", url)
                return {"projectStatus": {"status": "OK"}}
            if "/api/measures/component" in url:
                return {"component": {"measures": [{"metric": "alert_status", "value": "OK"}, {"metric": "coverage", "value": "84.7"}]}}
            raise AssertionError(f"unexpected URL: {url}")

        with contextlib.redirect_stdout(io.StringIO()):
            outcome = sonar.run_scanner_end(
                self.workspace,
                tool_path=self.tool,
                organization=ORG,
                project_key=PROJECT_KEY,
                sonar_region="",
                sha=SHA,
                token=TOKEN,
                coverage_rel_dir="TestResults/sonar-coverage",
                run_url=RUN_URL,
                ce_timeout_seconds=30.0,
                ce_poll_interval_seconds=0.0,
                summary_path=self.summary,
                runner_fn=fake_end_runner,
                api_get=fake_api_get,
                sleep_fn=lambda _: None,
            )
        self.assertEqual("OK", outcome.quality_gate)
        self.assertEqual("84.7%", outcome.coverage)
        summary_text = self.summary.read_text(encoding="utf-8")
        for expected in (SHA, RUN_URL, f"https://sonarcloud.io/dashboard?id={PROJECT_KEY}", "OK", "84.7%"):
            self.assertIn(expected, summary_text)

    def test_completed_red_quality_gate_exits_zero_and_records_error_status(self):
        coverage_file = self.workspace / "TestResults/sonar-coverage/unit/coverage.cobertura.xml"
        coverage_file.parent.mkdir(parents=True)
        coverage_file.write_text(VALID_COBERTURA, encoding="utf-8")

        def fake_end_runner(arguments, cwd, *, env, capture=False, timeout=None, secret=""):
            write_report_task(self.workspace)
            return ""

        def fake_api_get(url, token):
            if "/api/ce/task" in url:
                return {"task": {"id": "AZtask12345", "status": "SUCCESS", "componentKey": PROJECT_KEY, "analysisId": "AN-RED"}}
            if "/api/qualitygates/project_status" in url:
                return {"projectStatus": {"status": "ERROR"}}
            if "/api/measures/component" in url:
                return {"component": {"measures": [{"metric": "alert_status", "value": "ERROR"}, {"metric": "coverage", "value": "41.2"}]}}
            raise AssertionError(f"unexpected URL: {url}")

        with contextlib.redirect_stdout(io.StringIO()):
            outcome = sonar.run_scanner_end(
                self.workspace,
                tool_path=self.tool,
                organization=ORG,
                project_key=PROJECT_KEY,
                sonar_region="",
                sha=SHA,
                token=TOKEN,
                coverage_rel_dir="TestResults/sonar-coverage",
                run_url=RUN_URL,
                summary_path=self.summary,
                runner_fn=fake_end_runner,
                api_get=fake_api_get,
                sleep_fn=lambda _: None,
            )
        self.assertEqual("ERROR", outcome.quality_gate)
        self.assertEqual("41.2%", outcome.coverage)
        summary_text = self.summary.read_text(encoding="utf-8")
        self.assertIn("ERROR", summary_text)
        self.assertIn("41.2%", summary_text)

    def test_scanner_error_ce_failure_canceled_timeout_and_project_mismatch_fail_closed(self):
        coverage_file = self.workspace / "TestResults/sonar-coverage/unit/coverage.cobertura.xml"
        coverage_file.parent.mkdir(parents=True)
        coverage_file.write_text(VALID_COBERTURA, encoding="utf-8")

        # 1. Scanner end fails -> non-zero SonarError, token redacted.
        def failing_runner(arguments, cwd, *, env, capture=False, timeout=None, secret=""):
            raise sonar.SonarError(sonar.redact_secret(f"scanner failed with {TOKEN}", secret), 2)

        with self.assertRaises(sonar.SonarError) as ctx:
            sonar.run_scanner_end(
                self.workspace,
                tool_path=self.tool,
                organization=ORG,
                project_key=PROJECT_KEY,
                sonar_region="",
                sha=SHA,
                token=TOKEN,
                coverage_rel_dir="TestResults/sonar-coverage",
                runner_fn=failing_runner,
            )
        self.assertNotIn(TOKEN, str(ctx.exception))

        # 2. CE FAILED and CANCELED fail closed.
        for status in ("FAILED", "CANCELED"):
            with self.subTest(ce_status=status):
                with self.assertRaisesRegex(sonar.SonarError, status):
                    sonar.run_scanner_end(
                        self.workspace,
                        tool_path=self.tool,
                        organization=ORG,
                        project_key=PROJECT_KEY,
                        sonar_region="",
                        sha=SHA,
                        token=TOKEN,
                        coverage_rel_dir="TestResults/sonar-coverage",
                        runner_fn=lambda *a, **kw: (write_report_task(self.workspace), "")[1],
                        api_get=lambda url, token: {"task": {"id": "AZtask12345", "status": status, "componentKey": PROJECT_KEY, "errorMessage": "boom"}},
                        sleep_fn=lambda _: None,
                    )

        # 3. CE timeout fails closed.
        clock = [0.0]

        def advancing_sleep(seconds):
            clock[0] += max(seconds, 1.0)

        with self.assertRaisesRegex(sonar.SonarError, "timed out"):
            sonar.poll_ce_task(
                base_url="https://sonarcloud.io",
                ce_task_id="AZtask12345",
                expected_project_key=PROJECT_KEY,
                token=TOKEN,
                timeout_seconds=10.0,
                poll_interval_seconds=4.0,
                api_get=lambda url, token: {"task": {"id": "AZtask12345", "status": "IN_PROGRESS", "componentKey": PROJECT_KEY}},
                sleep_fn=advancing_sleep,
                monotonic_fn=lambda: clock[0],
            )

        # 4. report-task.txt project mismatch fails closed.
        with self.assertRaisesRegex(sonar.SonarError, "projectKey mismatch"):
            sonar.run_scanner_end(
                self.workspace,
                tool_path=self.tool,
                organization=ORG,
                project_key=PROJECT_KEY,
                sonar_region="",
                sha=SHA,
                token=TOKEN,
                coverage_rel_dir="TestResults/sonar-coverage",
                runner_fn=lambda *a, **kw: (write_report_task(self.workspace, project_key="Hexalith_Other"), "")[1],
            )

        # 5. CE componentKey mismatch fails closed.
        with self.assertRaisesRegex(sonar.SonarError, "componentKey mismatch"):
            sonar.poll_ce_task(
                base_url="https://sonarcloud.io",
                ce_task_id="AZtask12345",
                expected_project_key=PROJECT_KEY,
                token=TOKEN,
                api_get=lambda url, token: {"task": {"id": "AZtask12345", "status": "SUCCESS", "componentKey": "Hexalith_Wrong", "analysisId": "AN-1"}},
            )

    def test_missing_cobertura_coverage_fails_in_build_and_end(self):
        write_clean_conf(self.workspace)
        coverage_dir = self.workspace / "TestResults/sonar-coverage"
        coverage_dir.mkdir(parents=True)

        # Test command succeeds but emits no Cobertura XML -> must fail closed.
        def no_coverage_runner(arguments, cwd, *, env, capture=False, timeout=None, secret=""):
            if arguments[:2] == ["dotnet", "sln"]:
                return "Project(s)\n----------\ntest/Example.Tests/Example.Tests.csproj\n"
            if arguments[:2] == ["dotnet", "msbuild"]:
                return json.dumps({
                    "Properties": {
                        "IsTestProject": "true",
                        "TargetFramework": "net11.0",
                        "TargetFrameworks": "",
                        "IsCrossTargetingBuild": "false",
                        "XunitTestProject": "true",
                        "TargetPath": str(self.workspace / "bin/test.dll"),
                    }
                })
            return ""

        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(sonar.SonarError, "missing required Cobertura"):
                sonar.run_build_and_unit_coverage(
                    self.workspace,
                    repository=REPO,
                    solution="Example.slnx",
                    coverage_rel_dir="TestResults/sonar-coverage",
                    runner_fn=no_coverage_runner,
                )

        # Calling end without any Cobertura report fails closed before invoking dotnet-sonarscanner end.
        end_called = []
        with self.assertRaisesRegex(sonar.SonarError, "missing Cobertura"):
            sonar.run_scanner_end(
                self.workspace,
                tool_path=self.tool,
                organization=ORG,
                project_key=PROJECT_KEY,
                sonar_region="",
                sha=SHA,
                token=TOKEN,
                coverage_rel_dir="TestResults/sonar-coverage",
                runner_fn=lambda *a, **kw: end_called.append(a) or "",
            )
        self.assertEqual([], end_called)

    def test_isolated_cli_entrypoint_executes_with_python_I(self):
        script = Path(__file__).resolve().parents[1] / "ci_sonar.py"
        output_file = self.root / "github_output.txt"
        summary_file = self.root / "github_summary.md"

        env = {
            "PATH": os.environ.get("PATH", ""),
            "SONAR_PHASE": "gate",
            "SONAR_REPOSITORY": REPO,
            "SONAR_EVENT_NAME": "pull_request",
            "SONAR_REF": "refs/pull/7/merge",
            "SONAR_SHA": SHA,
            "SONAR_IS_FORK": "false",
            "SONAR_ENABLED": "true",
            "SONAR_MODULE_ROOT": "",
            "SONAR_ORGANIZATION": ORG,
            "SONAR_PROJECT_KEY": PROJECT_KEY,
            "SONAR_SOLUTION": "Example.slnx",
            "SONAR_REGION_INPUT": "",
            "SONAR_JOB_TIMEOUT_MINUTES": "45",
            "SONAR_RUN_URL": RUN_URL,
            "GITHUB_OUTPUT": str(output_file),
            "GITHUB_STEP_SUMMARY": str(summary_file),
        }
        result = subprocess.run(
            [sys.executable, "-I", str(script)],
            cwd=self.workspace,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("run=false", output_file.read_text(encoding="utf-8"))
        self.assertIn("non-credit", summary_file.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
