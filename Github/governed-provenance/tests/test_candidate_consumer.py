"""Offline dedicated job and credential boundaries. Only synthetic sentinels are used."""
import base64
import hmac
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import candidate_consumer as controller
import candidate_worker as worker

SENTINELS = {"GH_TOKEN": "fixture-api", "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "fixture-oidc",
             "ACTIONS_ID_TOKEN_REQUEST_URL": "https://fixture.invalid"}


class ConsumerTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.temp = self.root / "temp"
        self.temp.mkdir()
        self.source = self.root / "source"
        self.source.mkdir()
        self.runner = self.root / "runner"
        self.runner.mkdir()
        self.evidence = self.root / "TestResults/candidate"
        self.enterContext(patch.dict(os.environ, {
            "PATH": str(self.temp) + os.pathsep + os.defpath, "HOME": str(self.root),
            "GITHUB_WORKSPACE": str(self.root), "RUNNER_TEMP": str(self.temp), "GITHUB_ACTIONS": "true",
            "RUNNER_OS": "Linux", "RUNNER_ENVIRONMENT": "github-hosted", "GITHUB_REPOSITORY": "Hexalith/Orders",
            "GITHUB_RUN_ID": "101", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_JOB": "integration",
            "GITHUB_SHA": "a" * 40, "CI": "true",
        }, clear=True))
        self.addCleanup(os.umask, os.umask(0o077))

    def tool(self, body):
        path = self.temp / "dotnet"
        path.write_text("#!" + sys.executable + "\nimport os,sys,pathlib,json\n" + body)
        path.chmod(0o700)

    def test_isolated_failure_no_credential_or_owner(self):
        (self.source / "tests").mkdir()
        (self.source / "tests/a.csproj").touch()
        self.tool("""assert not any(k in os.environ for k in ('GH_TOKEN','GITHUB_TOKEN',
    'HEXALITH_CANDIDATE_GATE_CONFIG','ACTIONS_ID_TOKEN_REQUEST_URL','ACTIONS_ID_TOKEN_REQUEST_TOKEN'))
sys.exit(17)
""")
        os.environ.update(SENTINELS, HEXALITH_CANDIDATE_GATE_CONFIG="fixture-config")
        with self.assertRaises(subprocess.CalledProcessError) as failure:
            controller.isolated(self.source, {"IsolatedProjects": ["tests/a.csproj"]})
        self.assertEqual(failure.exception.returncode, 17)
        self.assertFalse((self.temp / worker.lifecycle.OWNER_RECEIPT).exists())

    def test_one_invocation_real_supervisor_and_retryable_exact_down(self):
        manifest = self.runner / ".config/dotnet-tools.json"
        manifest.parent.mkdir()
        manifest.write_text(json.dumps({"isRoot": True, "tools": {"hexalith.builds.module.cli": {
            "version": "7.0.0", "commands": ["hexalith-module"], "rollForward": False}}}))
        state = self.root / ".local/share/hexalith-builds/g4-runs"
        owner = {"schema": worker.lifecycle.SCHEMA, "executionContext": worker.lifecycle.ci_context(),
                 "runId": "a" * 32, "attemptId": "b" * 32, "environmentId": "c" * 32, "stateDirectory": str(state)}
        os.environ["OWNER"] = json.dumps(owner)
        diagnostic = state / "diagnostics" / owner["runId"]
        diagnostic.mkdir(parents=True)
        for name in worker.DOCUMENTS:
            (diagnostic / name).write_bytes(b'{"z": 1, "a": 2}')
        self.tool("""args = sys.argv[1:]
root = pathlib.Path.cwd()
owner = json.loads(os.environ["OWNER"])
assert 'GH_TOKEN' not in os.environ and 'ACTIONS_ID_TOKEN_REQUEST_TOKEN' not in os.environ
if '--version' in args:
    print('7.0.0')
elif 'test' in args:
    assert args.count('--mode=package') == args.count('--profile=platform-candidate') == 1
    assert len([a for a in args if a.startswith('--candidate-request=')]) == 1
    assert not any(a.startswith(('--filter', '--attach')) for a in args)
    pipe = pathlib.Path(os.environ["HEXALITH_CANDIDATE_AUTHORITY_PIPE"])
    assert json.loads(pipe.read_bytes())['GH_TOKEN'] == 'fixture-api'
    assert pipe.read_bytes() == b''
    receipt = pathlib.Path(next(a.split('=', 1)[1] for a in args if a.startswith('--ci-owner-receipt=')))
    receipt.write_text(json.dumps(owner))
    (root / 'once').touch(exist_ok=False)
    print(json.dumps({'outcome': {'exitCode': 'Success'}}))
elif 'down' in args:
    assert '--run-id=' + owner['runId'] in args
    with (root / 'downs').open('a') as f:
        f.write(owner['runId'] + '\\n')
    print(json.dumps({'runId': owner['runId'], 'outcome': {'exitCode':'Success'},
        'remainingResources':dict(containerIds=[],processIds=[],workspaceIds=[],claimIds=[],discoveryFailures=[],unverified=False)}))
else:
    sys.exit(12)
""")
        key, envelope = self.capture()
        self.producer.unlink()
        self.evidence.rmdir()
        (diagnostic / "candidate-capture.json").write_bytes(base64.b64decode(envelope))
        handoff = {"config": {"Suite": {"Profile": {}}}, "request": "e30=", "started": int(time.time()), "credentials": SENTINELS}
        with patch.object(worker, "clean"), patch("builtins.print") as transport:
            self.assertEqual(worker.execute("run", dict(handoff)), 0)
            controller.preserve(self.temp, key, transport.call_args.args[0])
            with self.assertRaises(ValueError):
                worker.execute("run", dict(handoff))
        with patch("builtins.print") as output:
            self.assertEqual(worker.execute("finalize", {"status": "success"}), 0)
        self.assertEqual((self.runner / "downs").read_text().splitlines(), [owner["runId"]] * 2)
        controller.record(self.root / "TestResults/retained", 0, output.call_args.args[0], "success")
        for name in worker.DOCUMENTS:
            self.assertEqual((self.root / "TestResults/retained" / name).read_bytes(), (diagnostic / name).read_bytes())

    def test_missing_cleanup_never_reaches_validation(self):
        with patch.object(controller, "enrollment", return_value={}), patch.object(subprocess, "run") as call:
            with self.assertRaises(FileNotFoundError):
                controller.execute("validate")
            call.assert_not_called()

    def test_allowlist_and_exact_original_order(self):
        data = b'{"z": 1, "a": 2}'
        records = {name: base64.b64encode(data).decode() for name in worker.DOCUMENTS}
        records["extra.txt"] = "unexpected"
        controller.record(self.evidence, 0, json.dumps({"allocated": True, "documents": records,
                          "verified": True, "status": "success"}), "success")
        self.assertEqual((self.evidence / "test-result.json").read_bytes(), data)
        self.assertFalse((self.evidence / "extra.txt").exists())

    def test_interrupted_execution_keeps_first_outcome_and_only_leftover_counts(self):
        worker.lifecycle.write_evidence(self.evidence, "execution.json", {
            "cancelled": True, "processExitCode": 130, "stderr": "fixture-api"})
        worker.lifecycle.write_cleanup_record(self.evidence, {
            "verified": False, "result": {"remainingResources": {"processIds": [7890], "claimIds": ["fixture-api"]}}})
        summary = worker.diagnostics(self.evidence)
        summary.update(status="cancelled", allocated=True)
        summary["attempts"][0]["remaining"]["containerIds"] = "fixture-api"
        with self.assertRaisesRegex(ValueError, "cleanup-unverified"):
            controller.record(self.evidence, 1, json.dumps(summary), "cancelled")
        report = (self.evidence / "cleanup.json").read_text()
        self.assertNotIn("fixture-api", report)
        self.assertNotIn("7890", report)
        data = json.loads(report)
        self.assertTrue(data["retryRequired"] and data["cancelled"])
        self.assertEqual(data["processExitCode"], 130)
        self.assertEqual(data["attempts"][0]["remaining"], {"processIds": 1, "claimIds": 1})

    def capture(self, **context):
        execution = dict(repository="Hexalith/Orders", workflowRunId="101", workflowAttempt=1, jobId="integration")
        execution.update(context)
        self.evidence.mkdir(parents=True, exist_ok=True)
        producer = dict(artifactEvidenceIdentity="original", artifactContentIdentities={"Orders": "member"})
        self.producer = self.evidence / "candidate-producer.json"
        self.producer.write_text(json.dumps(producer))
        body = json.dumps(dict(purpose="hexalith.candidate-observations.v1", terminal=dict(outcome="passed"),
                               observations=dict(producer=producer), bindings=dict(candidate=dict(committedRevision="a"*40),
                               environment=dict(executionContext=execution)))).encode()
        key = os.urandom(32)
        envelope = json.dumps({"body": base64.b64encode(body).decode(),
                               "mac": base64.b64encode(hmac.digest(key, body, "sha256")).decode()}).encode()
        return key, base64.b64encode(envelope)

    def test_controller_rechecks_original_before_validation(self):
        key, output = self.capture()
        controller.preserve(self.temp, key, output)
        with self.assertRaises(FileExistsError):
            controller.preserve(self.temp, key, output)
        (self.evidence / "cleanup.json").write_text(json.dumps(dict(verified=True, allocated=True, jobStatus="success")))
        os.environ.update(SENTINELS)
        self.tool("""assert 'validate-result' in sys.argv and '--output=json' in sys.argv and 'GH_TOKEN' not in os.environ
config = json.loads(pathlib.Path(os.environ["HEXALITH_CANDIDATE_GATE_CONFIG"]).read_text())
assert config["ArtifactEvidenceIdentity"] == "original" and config["ArtifactContentIdentities"] == {"Orders":"member"}
assert "VerificationKey" not in config
credentials = json.loads(pathlib.Path(os.environ["HEXALITH_CANDIDATE_AUTHORITY_PIPE"]).read_bytes())
assert "VerificationKey" in credentials and "CaptureKey" not in credentials
assert pathlib.Path(credentials["CapturePath"]).is_file()
""")
        with patch.object(controller, "enrollment", return_value={}), patch.object(controller.provision, "recheck") as recheck:
            self.assertEqual(controller.execute("validate"), 0)
            recheck.assert_called_once_with(SENTINELS["GH_TOKEN"])
        self.assertNotIn("HEXALITH_CANDIDATE_AUTHORITY_PIPE", os.environ)

    def test_named_producer_refusal(self):
        key, output = self.capture()
        controller.preserve(self.temp, key, output)
        self.producer.write_text(json.dumps({"artifactContentIdentities": {"Orders": "changed"}}))
        with self.assertRaisesRegex(ValueError, "candidate-producer-proof-required .*Orders"):
            controller.validation_inputs({}, self.temp, self.evidence)

        with patch.object(controller, "execute", side_effect=ValueError("candidate-producer-proof-required (Orders)")):
            self.assertEqual(controller.main("validate"), "HXP301 candidate-producer-proof-required (Orders)")
        with patch.object(controller, "execute", side_effect=ValueError("untrusted")):
            self.assertEqual(controller.main("validate"), "HXP301 candidate-consumer-unavailable")

    def test_untrusted_producer_is_never_an_authority(self):
        key, output = self.capture()
        controller.preserve(self.temp, key, output)
        for mutation in ({"artifactEvidenceIdentity": "changed"}, {"artifactContentIdentities": {"Orders": "changed"}},
                         {"artifactContentIdentities": {"Orders": "member", "Extra": "extra"}}, {"extra": True}):
            producer = json.loads(self.producer.read_text())
            self.producer.write_text(json.dumps(dict(producer, **mutation)))
            with self.assertRaisesRegex(ValueError, "candidate-producer-proof-required"):
                controller.validation_inputs({}, self.temp, self.evidence)
        self.producer.unlink()
        with self.assertRaisesRegex(ValueError, "candidate-producer-proof-required"):
            controller.validation_inputs({}, self.temp, self.evidence)

    def test_capture_is_single_attempt_and_authenticated(self):
        for mutation in (dict(repository="Hexalith/Other"), dict(workflowRunId="102"),
                         dict(workflowAttempt=2), dict(jobId="other")):
            key, output = self.capture(**mutation)
            with self.assertRaisesRegex(ValueError, "foreign-candidate-observation"):
                controller.preserve(self.temp, key, output)
        key, output = self.capture()
        with self.assertRaisesRegex(ValueError, "authentication-unavailable"):
            controller.preserve(self.temp, os.urandom(32), output)
        controller.preserve(self.temp, key, output)
        store = self.temp / "protected-candidate"
        (store / "capability").unlink()
        with self.assertRaisesRegex(ValueError, "candidate-observation-authentication-unavailable"):
            controller.validation_inputs({}, self.temp, self.evidence)
