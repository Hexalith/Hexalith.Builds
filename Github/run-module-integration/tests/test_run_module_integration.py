"""Executable controls for exact ownership, blocking integration and finalization."""

import importlib.util
import hashlib
import copy
import errno
import json
import os
from pathlib import Path
import subprocess  # nosec B404 -- only a fixed interpreter and this test's temporary fixture are executed.
import signal
import shutil
import sys
import time
import tempfile
import threading
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("integration", Path(__file__).parents[1] / "run_module_integration.py")
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)
CI = {
    "GITHUB_ACTIONS": "true",
    "GITHUB_REPOSITORY": "o/r",
    "GITHUB_RUN_ID": "101",
    "GITHUB_RUN_ATTEMPT": "2",
    "GITHUB_JOB": "ci",
    "RUNNER_ENVIRONMENT": "github-hosted",
    "RUNNER_OS": "Linux",
}


FAKE_TOOL = r'''
import fcntl, json, os, pathlib, signal, subprocess, sys, time
root = pathlib.Path.cwd()
args = sys.argv[1:]
scenario = os.environ.get('FAKE_SCENARIO', 'success')
if '--version' in args:
    print('9.9.9')
    sys.exit(0)
owner = json.loads(os.environ['FAKE_CI_OWNER'])
def resources(**changes):
    value = {key: [] for key in ('containerIds', 'processIds', 'workspaceIds', 'claimIds', 'discoveryFailures')}
    value['unverified'] = False
    value.update(changes)
    return value
if 'down' in args:
    number = len(list(root.glob('actual-down-*.json'))) + 1
    down_run_id = next((arg.split('=', 1)[1] for arg in args if arg.startswith('--run-id=')), owner['runId']) if os.environ.get('FAKE_DOWN_ECHO_RUN_ID') == '1' else owner['runId']
    record = {'runId': down_run_id, 'jobStatus': os.environ.get('HEXALITH_CI_JOB_STATUS'), 'args': args}
    lock = os.environ.get('FAKE_LOCK')
    if lock:
        handle = open(lock, 'a+')
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            record['locked'] = True
            (root / f'actual-down-{number}.json').write_text(json.dumps(record))
            print(json.dumps({'runId': down_run_id, 'outcome': {'exitCode': 'TopologyOrLifecycle', 'ruleId': 'HXR037'},
                              'remainingResources': resources(unverified=True)}))
            sys.exit(3)
    if scenario == 'owned-survivor':
        apphost = int((root / 'actual-apphost-ready').read_text())
        record['startedAtNs'] = time.time_ns()
        descendant = int((root / 'actual-apphost-child').read_text())
        def alive(pid):
            # A killed but unreaped child is a zombie, not a live process.
            try:
                return pathlib.Path(f'/proc/{pid}/stat').read_text().rpartition(')')[2].split()[0] not in ('Z', 'X')
            except FileNotFoundError:
                return False
        record['appHostAlive'] = alive(apphost)
        record['appHostChildAlive'] = alive(descendant)
        (root / f'actual-down-{number}.json').write_text(json.dumps(record))
        if record['appHostAlive']:
            # The real down stops owned processes only after it recorded attachment withdrawal.
            os.kill(apphost, signal.SIGTERM)
            while (root / 'actual-apphost-alive').exists():
                time.sleep(0.01)
        if record['appHostChildAlive']:
            os.kill(descendant, signal.SIGKILL)
    if scenario == 'binary-down':
        sys.stdout.buffer.write(b'\xff\xfe not utf-8')
        (root / f'actual-down-{number}.json').write_text(json.dumps(record))
        sys.exit(0)
    (root / f'actual-down-{number}.json').write_text(json.dumps(record))
    print(json.dumps({'runId': down_run_id, 'outcome': {'exitCode': 'Success'}, 'remainingResources': resources()}))
    sys.exit(0)
assert 'test' in args
receipt = pathlib.Path(next(arg.split('=', 1)[1] for arg in args if arg.startswith('--ci-owner-receipt=')))
(root / 'actual-tool-args.json').write_text(json.dumps(args))
(root / 'actual-tool-stdin.json').write_text(json.dumps(sys.stdin.read()))
def write_receipt():
    receipt.write_text(json.dumps(owner)); receipt.chmod(0o600)
def report(code):
    print(json.dumps({'outcome': {'exitCode': code}}), flush=True)
if scenario == 'shared-success':
    write_receipt()
    result = pathlib.Path(owner['stateDirectory']) / 'diagnostics' / owner['runId'] / 'test-result.json'
    payload = {'outcome': {'exitCode': 'Success'}, 'runId': owner['runId'], 'testResultPath': str(result)}
    if 'FAKE_ATTACHED_RESULTS' in os.environ:
        payload['attachedResults'] = json.loads(os.environ['FAKE_ATTACHED_RESULTS'])
    print(json.dumps(payload))
    sys.exit(int(os.environ.get('FAKE_EXIT_CODE', '0')))
if scenario == 'success':
    write_receipt(); report('Success'); sys.exit(0)
if scenario == 'success-without-receipt':
    report('Success'); sys.exit(0)
if scenario == 'zero-not-success':
    write_receipt(); report('ProductOrTest'); sys.exit(0)
if scenario == 'failure':
    write_receipt(); report('ProductOrTest'); sys.exit(17)
if scenario == 'invalid-output':
    write_receipt()
    sys.stderr.write('tool failed: password=hunter2 ' + 'Q' * 48 + '\n')
    print('interrupted')
    sys.exit(1)
def interrupted(signum, frame):
    (root / 'actual-tool-signal').write_text(str(signum))
    report('Cancelled')
    sys.exit(130)
def start_apphost(*extra):
    """A composed child of the tool, tagged with the owner run like the real AppHost; it records its first signal."""
    code = ("import os, pathlib, signal, sys, time\n"
            "root = pathlib.Path(sys.argv[1])\n"
            "def first(signum, frame):\n"
            "    path = root / 'actual-apphost-signal'\n"
            "    if not path.exists():\n"
            "        path.write_text(f'{signum} {time.time_ns()}')\n"
            "    (root / 'actual-apphost-alive').unlink(missing_ok=True)\n"
            "    os._exit(0)\n"
            "signal.signal(signal.SIGINT, first)\n"
            "signal.signal(signal.SIGTERM, first)\n"
            "if len(sys.argv) > 2:\n"
            "    import subprocess\n"
            "    plain = {key: value for key, value in os.environ.items() if key != 'HEXALITH_G4_RUN_ID'}\n"
            "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], env=plain)\n"
            "    (root / 'actual-apphost-child').write_text(str(child.pid))\n"
            "(root / 'actual-apphost-alive').write_text('1')\n"
            "(root / 'actual-apphost-ready').write_text(str(os.getpid()))\n"
            "while True:\n"
            "    time.sleep(0.02)\n")
    environment = dict(os.environ, HEXALITH_G4_RUN_ID=owner['runId'])
    child = subprocess.Popen([sys.executable, '-c', code, str(root), *extra], env=environment)
    while not (root / 'actual-apphost-ready').exists():
        time.sleep(0.01)
    return child
if scenario == 'muxer-apphost' and os.environ.get('FAKE_ROLE') != 'tool':
    # The gated `dotnet tool run` muxer: it keeps waiting on SIGINT and forwards SIGTERM to the tool it runs.
    tool = subprocess.Popen([sys.argv[0]] + args, env=dict(os.environ, FAKE_ROLE='tool'))
    signal.signal(signal.SIGINT, lambda signum, frame: None)
    signal.signal(signal.SIGTERM, lambda signum, frame: tool.send_signal(signal.SIGTERM))
    while True:
        try:
            sys.exit(tool.wait())
        except InterruptedError:
            continue
if scenario == 'muxer-apphost':
    write_receipt()
    apphost = start_apphost()
    def withdraw_then_stop(signum, frame):
        (root / 'actual-tool-signal').write_text(str(signum))
        (root / 'actual-withdrawn').write_text(str(time.time_ns()))
        apphost.send_signal(signal.SIGTERM)
        apphost.wait()
        report('Cancelled')
        sys.exit(130)
    # Like the real tool: only SIGINT is cooperative; SIGTERM ends it before withdrawal.
    signal.signal(signal.SIGINT, withdraw_then_stop)
if scenario == 'owned-survivor':
    # The tool fails after a refused withdrawal and deliberately leaves its owned AppHost for the exact down.
    write_receipt()
    start_apphost('with-untagged-child')
    report('TopologyOrLifecycle')
    os._exit(1)
if scenario == 'ignore-all':
    def logged(signum, frame):
        with open(root / 'actual-tool-signals', 'a') as stream:
            stream.write(f'{signum} {time.monotonic()}\n')
    signal.signal(signal.SIGINT, logged)
    signal.signal(signal.SIGTERM, logged)
    write_receipt()
if scenario in ('wait', 'wait-before-receipt'):
    signal.signal(signal.SIGINT, interrupted)
    signal.signal(signal.SIGTERM, interrupted)
    if scenario == 'wait':
        write_receipt()
elif scenario == 'timeout':
    # Like the real tool: SIGINT is the cooperative stop and SIGTERM kills it without withdrawal.
    signal.signal(signal.SIGINT, interrupted)
    write_receipt()
elif scenario == 'stubborn-late-receipt':
    def late(signum, frame):
        write_receipt()
        (root / 'actual-tool-signal').write_text(str(signum))
    signal.signal(signal.SIGINT, late)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
elif scenario == 'lock-orphan':
    write_receipt()
    if os.fork() == 0:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        handle = open(os.environ['FAKE_LOCK'], 'a+')
        fcntl.flock(handle, fcntl.LOCK_EX)
        (root / 'actual-orphan-ready').write_text(str(os.getpid()))
        while True:
            time.sleep(0.05)
    while not (root / 'actual-orphan-ready').exists():
        time.sleep(0.01)
    report('Success')
    sys.exit(0)
(root / 'actual-tool-ready').write_text(str(os.getpid()))
while True:
    time.sleep(0.02)
'''


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.runner_temp = self.root / "runner-temp"
        self.runner_temp.mkdir()
        values = dict(
            CI,
            XDG_DATA_HOME=str(self.root / "data"),
            GITHUB_WORKSPACE=str(self.root),
            RUNNER_TEMP=str(self.runner_temp),
        )
        self.environment = patch.dict(os.environ, values, clear=False)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.state = self.root / "data" / "hexalith-builds" / "g4-runs"
        self.state.mkdir(parents=True)
        self.receipt = self.runner_temp / "hexalith-ci-owner.json"
        self.evidence = self.root / "TestResults" / "module-integration"
        self.owner = {
            "schema": helper.SCHEMA,
            "runId": "a" * 32,
            "attemptId": "b" * 32,
            "environmentId": "c" * 32,
            "executionContext": helper.ci_context(),
            "stateDirectory": str(self.state),
        }
        (self.root / "module.json").write_text(
            json.dumps({"modules": [{"tests": [{"name": "real", "mode": "package"}]}]})
        )

    def write_receipt(self):
        self.receipt.write_text(json.dumps(self.owner))
        self.receipt.chmod(0o600)

    def fake_tool(self, scenario, **extra):
        """Install a fake `dotnet` on PATH that records how the gated tool and its exact down were invoked."""
        tools = self.root / "fake-tools"
        tools.mkdir(exist_ok=True)
        executable = tools / "dotnet"
        executable.write_text("#!" + sys.executable + "\n" + FAKE_TOOL)
        executable.chmod(0o700)
        values = {"PATH": str(tools) + os.pathsep + os.environ["PATH"], "FAKE_SCENARIO": scenario,
                  "FAKE_CI_OWNER": json.dumps(self.owner), **extra}
        return patch.dict(os.environ, values)

    def latest_cleanup(self):
        records = sorted(self.evidence.glob("cleanup-*.json"), key=lambda path: int(path.stem.split("-")[1]))
        return json.loads(records[-1].read_text())

    def evidence_names(self):
        return {path.name for path in self.evidence.iterdir() if not path.name.startswith("cleanup-")}

    def downs(self):
        return [json.loads(path.read_text()) for path in sorted(self.root.glob("actual-down-*.json"))]

    def cleanup_record(self, number):
        return json.loads((self.evidence / helper.CLEANUP_RECORD.format(number)).read_text())

    def reset_job_records(self):
        for path in (self.receipt, helper.process_record_path(self.receipt)):
            path.unlink(missing_ok=True)
        for path in self.root.glob("actual-*"):
            path.unlink()
        if self.evidence.exists():
            for path in self.evidence.iterdir():
                path.unlink()

    def wait_until(self, condition, seconds=10):
        deadline = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), deadline, "The fixture condition was not observed in time.")
            time.sleep(0.01)

    def wait_for(self, path, seconds=10):
        self.wait_until(path.exists, seconds)
        return path

    def workflow_step_body(self, name):
        workflow = (Path(__file__).resolve().parents[3] / ".github/workflows/domain-ci-v2.yml").read_text()
        block = workflow.split("      - name: " + name + "\n", 1)[1].split("\n      - ", 1)[0]
        body = block.split("        run: |\n", 1)[1]
        return "\n".join(line[10:] for line in body.splitlines()) + "\n"

    def step_environment(self, scenario):
        """The exact workflow-owned helper layout, verified-preparation inputs and fake tool for a v2 step."""
        execution = self.root / ".hexalith" / "builds-execution" / "Github"
        for relative in ("run-module-integration/run_module_integration.py", "prepare-module-build/prepare_module_build.py"):
            target = execution / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((Path(helper.__file__).resolve().parents[1] / relative).read_bytes())
        environment = self._real_helper_environment()
        with self.fake_tool(scenario):
            environment.update({key: os.environ[key] for key in ("PATH", "FAKE_SCENARIO", "FAKE_CI_OWNER")})
        environment.update(MODULE_MANIFEST="module.json", INTEGRATION_PROFILES="real", INTEGRATION_REFERENCE_OWNERS="",
                           JOB_TIMEOUT_MINUTES="45", JOB_STARTED_EPOCH=str(int(time.time()) - 300))
        return environment

    def start_step(self, scenario, **extra):
        environment = self.step_environment(scenario)
        environment.update(extra)
        script = self.root / "integration-step.sh"
        script.write_text(self.workflow_step_body("Runner-owned package integration"))
        return subprocess.Popen(["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)], cwd=self.root,  # nosec B603
                                env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                start_new_session=True)

    def run_finalizer_step(self, job_status):
        environment = self.step_environment(os.environ.get("FAKE_SCENARIO", "success"))
        environment["CI_JOB_STATUS"] = job_status
        script = self.root / "finalizer-step.sh"
        script.write_text(self.workflow_step_body("Finalize exact CI owner"))
        return subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)], cwd=self.root,  # nosec B603
                              env=environment, capture_output=True, text=True, timeout=120, check=False)

    def stop_step(self, step):
        if step.poll() is None:
            step.kill()
            step.communicate(timeout=10)
        record = helper.process_record_path(self.receipt)
        if record.exists():
            recorded = json.loads(record.read_text())
            helper.terminate_processes(lambda: helper.session_processes(recorded), recorded["session"], wait=0.5)

    def _real_helper_environment(self):
        configuration = self.root / ".config"
        configuration.mkdir(exist_ok=True)
        (configuration / "dotnet-tools.json").write_text(
            json.dumps(
                {
                    "isRoot": True,
                    "tools": {
                        "hexalith.builds.module.cli": {
                            "version": "9.9.9",
                            "rollForward": False,
                            "commands": ["hexalith-module"],
                        }
                    },
                }
            )
        )
        imports = self.root / "prepared" / "source-mapping"
        imports.mkdir(parents=True, exist_ok=True)
        environment = os.environ.copy()
        for key, filename in helper._prepare.IMPORTS.items():
            path = imports / filename
            path.write_text("<Project />")
            environment[key] = str(path)
        digest = "d" * 64
        (imports / "mapping.json").write_text(json.dumps({"Mode": "package", "HasGit": True, "ContentHash": digest}))
        environment.update(Configuration="Release", HEXALITH_SOURCE_MAPPING_HASH=digest)
        return environment

    def published_diagnostics(self):
        directory = self.state / "diagnostics" / self.owner["runId"]
        directory.mkdir(parents=True, exist_ok=True)
        bodies = {
            "lifecycle": ("lifecycle", ".json", json.dumps({
                "runId": self.owner["runId"], "outcome": "failed", "cause": "test-failure",
                "cleanup": "complete", "discoveryUnverified": False, "discoveryFailures": [],
                "ruleIds": ["HXT001"], "terminalRuleIds": ["HXT001"],
            }, indent=2).encode() + b"\n"),
            "native-report": ("native", ".trx", (
                b'<?xml version="1.0"?><TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010">'
                b'<Results><UnitTestResult testName="RequiredNativeFact" outcome="Passed" /></Results></TestRun>\n'
            )),
            "functional-observations": ("functional-observations", ".json", json.dumps({
                "runId": self.owner["runId"], "status": "functional-observations-passed",
                "qualificationCredit": False, "observations": {"persisted": True},
            }, indent=2).encode() + b"\n"),
        }
        manifest = {"schema": "hexalith.executing-tool-manifest.v1", "algorithm": "sha256", "binaries": [
            {"name": "Hexalith.Builds.Module.Cli.dll", "contentIdentity": "sha256:" + "1" * 64},
            {"name": "Hexalith.Builds.Tooling.dll", "contentIdentity": "sha256:" + "2" * 64},
        ]}
        bodies["executing-tool"] = ("executing-tool", ".json", json.dumps(manifest, separators=(",", ":")).encode())
        bodies["termination"] = ("termination", ".json", json.dumps({
            "runId": self.owner["runId"], "ownedWork": [{"id": "native:" + self.owner["runId"], "status": "terminated"}],
            "environmentAccess": [{"id": "access:" + self.owner["runId"], "status": "terminated"}], "leftoverWorkIds": [],
        }).encode())
        references = []
        files = {}
        for identity, (prefix, suffix, body) in bodies.items():
            digest = hashlib.sha256(body).hexdigest()
            filename = prefix + "-" + digest + suffix
            path = directory / filename
            path.write_bytes(body)
            path.chmod(0o600)
            references.append({"id": identity, "classification": "internal", "redacted": True,
                               "reference": filename, "contentIdentity": "sha256:" + digest})
            files[filename] = body
        fixture = Path(__file__).resolve().parents[3] / "test/fixtures/module/test-environment-v1/result.json"
        result = json.loads(fixture.read_text())
        result["bindings"]["run"].update({key: self.owner[key] for key in ("runId", "attemptId", "environmentId")})
        result["bindings"]["run"]["ownerRunId"] = self.owner["runId"]
        result["bindings"]["environment"].update(mode="package", executionContext=self.owner["executionContext"])
        result["terminal"] = {"outcome": "failed", "recordedAt": "2026-11-04T05:28:06Z", "cause": "test-failure", "diagnosticIds": ["lifecycle"]}
        result["diagnostics"] = references
        result["bindings"]["tool"] = {"state": "populated", "name": "hexalith-module", "version": "1.2.3",
            "contentIdentity": "sha256:" + hashlib.sha256(bodies["executing-tool"][2]).hexdigest(),
            **{key: {"state": "not-yet-populated"} for key in ("buildsAdoption", "platformAcceptance", "integrationQualification")}}
        result["termination"] = {"state": "populated", "ownedWork": [
            {"id": "native:" + self.owner["runId"], "status": "terminated", "observedAt": "2026-11-04T05:28:06Z", "diagnosticIds": ["termination"]},
            {"id": "environment:" + self.owner["runId"], "status": "terminated", "observedAt": "2026-11-04T05:28:06Z", "diagnosticIds": ["termination"]}],
            "environmentAccess": [{"id": "access:" + self.owner["runId"], "status": "terminated", "observedAt": "2026-11-04T05:28:06Z", "diagnosticIds": ["termination"]}],
            "leftoverWorkIds": [], "failures": []}
        self.publish_result(directory, result)
        return directory, result, files

    def publish_result(self, directory, result):
        path = directory / "test-result.json"
        path.write_text(json.dumps(result, indent=2))
        path.chmod(0o600)

    def test_published_redacted_diagnostics_survive_cleanup_byte_for_byte_and_retry(self):
        self.write_receipt()
        _, result, files = self.published_diagnostics()
        with patch.object(helper, "verify_tool"), patch.object(
            helper, "run_down", return_value=self.down_result()
        ):
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 0)
            for filename, body in files.items():
                with self.subTest(reference=filename):
                    self.assertTrue((self.evidence / filename).is_file(), "Published diagnostic must survive owned cleanup.")
                    self.assertEqual((self.evidence / filename).read_bytes(), body)
            before = {name: (self.evidence / name).stat().st_mtime_ns for name in files if (self.evidence / name).exists()}
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 0)
        self.assertEqual(before, {name: (self.evidence / name).stat().st_mtime_ns for name in before})
        retained = json.loads((self.evidence / "test-result.json").read_text())
        self.assertEqual(retained["terminal"], result["terminal"])
        self.assertEqual(retained["bindings"]["tool"], result["bindings"]["tool"])
        self.assertEqual(retained["bindings"]["deadlines"]["startup"], result["bindings"]["deadlines"]["startup"])
        self.assertEqual(retained["termination"], result["termination"])

    def test_executing_manifest_must_match_the_receipt_bound_results_original_tool(self):
        self.write_receipt()
        directory, result, _ = self.published_diagnostics()
        result["bindings"]["tool"]["contentIdentity"] = "sha256:" + "0" * 64
        self.publish_result(directory, result)
        with patch.object(helper, "verify_tool"), patch.object(helper, "run_down", return_value=self.down_result()):
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 1)
        self.assertFalse(list(self.evidence.glob("executing-tool-*.json")))

    def test_malformed_executing_manifest_refuses_without_escaping_collection(self):
        self.write_receipt()
        directory, baseline, _ = self.published_diagnostics()
        reference = next(item for item in baseline["diagnostics"] if item["id"] == "executing-tool")
        original = json.loads((directory / reference["reference"]).read_text())
        for fault in ("hash-type", "extra-field", "tool-type"):
            result = copy.deepcopy(baseline)
            manifest = copy.deepcopy(original)
            if fault == "hash-type":
                manifest["binaries"][0]["contentIdentity"] = 123
            elif fault == "extra-field":
                manifest["unexpected"] = "unclassified"
            body = json.dumps(manifest).encode()
            digest = hashlib.sha256(body).hexdigest()
            filename = "executing-tool-" + digest + ".json"
            path = directory / filename
            path.write_bytes(body)
            path.chmod(0o600)
            next(item for item in result["diagnostics"] if item["id"] == "executing-tool").update(reference=filename, contentIdentity="sha256:" + digest)
            result["bindings"]["tool"] = None if fault == "tool-type" else {**result["bindings"]["tool"], "contentIdentity": "sha256:" + digest}
            self.publish_result(directory, result)
            with self.subTest(fault=fault), patch.object(helper, "verify_tool"), patch.object(helper, "run_down", return_value=self.down_result()):
                self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 1)

    def assert_declared_result_refuses_after_exact_cleanup(self, directory, result, terminal):
        self.publish_result(directory, result)
        with patch.object(helper, "verify_tool"), patch.object(
            helper, "run_down", return_value=self.down_result()
        ) as cleanup:
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 1)
            cleanup.assert_called_once()
            self.assertIn("--run-id=" + self.owner["runId"], cleanup.call_args.args[0])
            self.assertEqual(self.latest_cleanup()["result"]["outcome"]["exitCode"], "Success")
            self.assertEqual(json.loads((self.evidence / "test-result.json").read_text())["terminal"], terminal)

    def test_unclassified_or_unsafe_diagnostic_references_refuse_after_exact_cleanup(self):
        self.write_receipt()
        directory, baseline, _ = self.published_diagnostics()
        filename = baseline["diagnostics"][0]["reference"]
        mutations = {
            "id": {"id": "native-endpoint-credentials"},
            "name": {"reference": "native-endpoint-credentials.json"},
            "hash": {"contentIdentity": "sha256:" + "0" * 64},
            "digest-case": {"reference": filename.upper()},
            "redacted": {"redacted": "true"},
            "classification": {"classification": "secret"},
            "traversal": {"reference": "../" + filename},
            "absolute": {"reference": str(directory / filename)},
            "suffix": {"reference": filename + ".json"},
            "fields": {"path": "owner.json"},
        }
        for fault, changes in mutations.items():
            result = copy.deepcopy(baseline)
            result["diagnostics"][0].update(changes)
            with self.subTest(fault=fault):
                self.assert_declared_result_refuses_after_exact_cleanup(directory, result, baseline["terminal"])

    def test_duplicate_or_excess_diagnostic_references_refuse_after_exact_cleanup(self):
        self.write_receipt()
        directory, baseline, _ = self.published_diagnostics()
        for fault, count in (("duplicate", 2), ("count", 4)):
            result = copy.deepcopy(baseline)
            result["diagnostics"] = [result["diagnostics"][0]] * count
            with self.subTest(fault=fault):
                self.assert_declared_result_refuses_after_exact_cleanup(directory, result, baseline["terminal"])

    def test_foreign_diagnostic_owner_bindings_refuse_after_exact_cleanup(self):
        self.write_receipt()
        directory, baseline, _ = self.published_diagnostics()
        for fault, key in (("foreign-run", "runId"), ("foreign-attempt", "attemptId"), ("foreign-environment", "environmentId")):
            result = copy.deepcopy(baseline)
            with self.subTest(fault=fault):
                result["bindings"]["run"][key] = "f" * 32
                self.assert_declared_result_refuses_after_exact_cleanup(directory, result, baseline["terminal"])
        result = copy.deepcopy(baseline)
        result["bindings"]["environment"]["executionContext"] = {"kind": "local"}
        with self.subTest(fault="foreign-context"):
            self.assert_declared_result_refuses_after_exact_cleanup(directory, result, baseline["terminal"])
        for field, value in (("bindings", []), ("policyId", "foreign")):
            result = copy.deepcopy(baseline)
            result[field] = value
            with self.subTest(field=field):
                self.assert_declared_result_refuses_after_exact_cleanup(directory, result, baseline["terminal"])

    def test_missing_changed_foreign_oversized_or_nonprivate_diagnostic_bytes_refuse(self):
        self.write_receipt()
        directory, result, files = self.published_diagnostics()
        reference = result["diagnostics"][0]
        original = files[reference["reference"]]
        for fault in ("missing", "changed", "foreign", "size", "symlink", "hardlink", "permissions", "fifo"):
            path = directory / reference["reference"]
            if path.exists() or path.is_symlink():
                path.unlink()
            body = original
            if fault == "changed":
                body += b" "
            if fault == "foreign":
                body = original.replace(self.owner["runId"].encode(), b"f" * 32)
            if fault == "size":
                body = original + b" " * (1024 * 1024)
            if fault == "symlink":
                path.symlink_to(directory / result["diagnostics"][1]["reference"])
            elif fault == "hardlink":
                os.link(directory / result["diagnostics"][1]["reference"], path)
            elif fault == "fifo":
                os.mkfifo(path, 0o600)
            elif fault != "missing":
                path.write_bytes(body)
                path.chmod(0o644 if fault == "permissions" else 0o600)
            updated = copy.deepcopy(result)
            if fault in ("foreign", "size"):
                digest = hashlib.sha256(body).hexdigest()
                target = directory / ("lifecycle-" + digest + ".json")
                path.rename(target)
                updated["diagnostics"][0].update(reference=target.name, contentIdentity="sha256:" + digest)
            self.publish_result(directory, updated)
            with self.subTest(fault=fault), patch.object(helper, "verify_tool"), patch.object(
                helper, "run_down", return_value=self.down_result()
            ) as cleanup:
                self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 1)
                cleanup.assert_called_once()
                self.assertEqual(self.latest_cleanup()["result"]["outcome"]["exitCode"], "Success")

    def test_native_and_functional_report_size_bounds_follow_the_actual_writers(self):
        self.write_receipt()
        directory, baseline, _ = self.published_diagnostics()
        for identity, limit in (("native-report", 4 * 1024 * 1024), ("functional-observations", 1024 * 1024)):
            for overflow in (False, True):
                result = copy.deepcopy(baseline)
                reference = next(item for item in result["diagnostics"] if item["id"] == identity)
                original = (directory / reference["reference"]).read_bytes()
                body = original + b" " * (limit - len(original) + int(overflow))
                digest = hashlib.sha256(body).hexdigest()
                prefix, suffix = ("native", ".trx") if identity == "native-report" else ("functional-observations", ".json")
                path = directory / (prefix + "-" + digest + suffix)
                path.write_bytes(body)
                path.chmod(0o600)
                reference.update(reference=path.name, contentIdentity="sha256:" + digest)
                self.publish_result(directory, result)
                with self.subTest(identity=identity, overflow=overflow), patch.object(helper, "verify_tool"), patch.object(
                    helper, "run_down", return_value=self.down_result()
                ):
                    self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), int(overflow))

    def test_diagnostic_destination_is_private_immutable_and_never_follows_links(self):
        self.write_receipt()
        _, _, files = self.published_diagnostics()
        self.evidence.mkdir(parents=True)
        filename, body = next(iter(files.items()))
        sentinel = self.root / "sentinel"
        sentinel.write_bytes(b"sentinel unchanged")
        sentinel.chmod(0o600)
        target = self.evidence / filename
        for fault in ("changed", "symlink", "hardlink", "permissions"):
            if target.exists() or target.is_symlink():
                target.unlink()
            if fault == "symlink":
                target.symlink_to(sentinel)
            elif fault == "hardlink":
                os.link(sentinel, target)
            else:
                target.write_bytes(b"changed" if fault == "changed" else body)
                target.chmod(0o644 if fault == "permissions" else 0o600)
            with self.subTest(fault=fault), patch.object(helper, "verify_tool"), patch.object(
                helper, "run_down", return_value=self.down_result()
            ):
                self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 1)
                self.assertEqual(sentinel.read_bytes(), b"sentinel unchanged")
        target.unlink()
        with patch.object(helper, "verify_tool"), patch.object(helper, "run_down", return_value=self.down_result()):
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 0)
        self.assertEqual(target.read_bytes(), body)
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_collection_refusal_preserves_native_failure_and_still_finishes_exact_cleanup(self):
        self.write_receipt()
        directory, result, _ = self.published_diagnostics()
        (directory / result["diagnostics"][0]["reference"]).unlink()
        with self.fake_tool("failure"), patch.object(helper, "verify_tool"):
            self.assertEqual(helper.execute_integration(helper.TOOL + ["test", "--ci-owner-receipt=" + str(self.receipt)],
                                                        self.root, self.receipt, self.evidence, 60), 17)
        self.assertEqual(len(self.downs()), 1)
        self.assertEqual(json.loads((self.evidence / "test-result.json").read_text())["terminal"], result["terminal"])
        self.assertEqual(self.cleanup_record(1)["result"]["outcome"]["exitCode"], "Success")

    def test_diagnostic_directory_symlinks_and_unrelated_metadata_never_escape_the_artifact_boundary(self):
        self.write_receipt()
        directory, _, files = self.published_diagnostics()
        for name in ("plan.json", "source-mapping.json", "native-endpoint-credentials.json", "apphost.log"):
            (directory / name).write_text("private-endpoint-sentinel")
        (directory / "owner.json").write_text(json.dumps(self.owner))
        (directory / "owner.json").chmod(0o600)
        held = directory.with_name("held-owner")

        def replace_after_owner_validation(*args, **kwargs):
            directory.rename(held)
            directory.symlink_to(held, target_is_directory=True)
            return self.down_result()

        with patch.object(helper, "verify_tool"), patch.object(helper, "run_down", side_effect=replace_after_owner_validation) as cleanup:
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 1)
            cleanup.assert_called_once()
        directory.unlink()
        held.rename(directory)
        with patch.object(helper, "verify_tool"), patch.object(helper, "run_down", return_value=self.down_result()):
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 0)
        self.assertEqual(self.evidence_names(), {"test-result.json", *files})
        self.assertNotIn("private-endpoint-sentinel", b"".join(path.read_bytes() for path in self.evidence.iterdir()).decode())

    def assert_collection_failure_can_retry(self, fault):
        self.write_receipt()
        _, result, files = self.published_diagnostics()
        real_publication = helper.write_diagnostic

        def faulted_publication(*args, **kwargs):
            # The fault targets diagnostic publication only; evidence records keep their own durable writes.
            with fault:
                return real_publication(*args, **kwargs)

        with patch.object(helper, "verify_tool"), patch.object(helper, "run_down", return_value=self.down_result()):
            with patch.object(helper, "write_diagnostic", side_effect=faulted_publication):
                self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 1)
            self.assertFalse(any((self.evidence / name).exists() for name in files), "Incomplete publication must not occupy an immutable final name.")
            self.assertEqual(self.evidence_names(), {"test-result.json"})
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 0)
        self.assertEqual({name: (self.evidence / name).read_bytes() for name in files}, files)
        self.assertEqual(json.loads((self.evidence / "test-result.json").read_text())["terminal"], result["terminal"])
        self.assertEqual(self.latest_cleanup()["result"]["outcome"]["exitCode"], "Success")

    def test_partial_diagnostic_write_never_strands_a_final_name_and_identical_retry_succeeds(self):
        real_open = os.fdopen

        class InterruptedWrite:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.stream.close()

            def fileno(self):
                return self.stream.fileno()

            def write(self, body):
                self.stream.write(body[:11])
                self.stream.flush()
                raise OSError("simulated interrupted diagnostic write")

        def interrupted_open(descriptor, mode, *args, **kwargs):
            stream = real_open(descriptor, mode, *args, **kwargs)
            return InterruptedWrite(stream) if mode == "wb" else stream

        self.assert_collection_failure_can_retry(patch.object(helper.os, "fdopen", side_effect=interrupted_open))

    def test_failed_diagnostic_flush_never_publishes_a_final_name_and_identical_retry_succeeds(self):
        self.assert_collection_failure_can_retry(patch.object(helper.os, "fsync", side_effect=OSError("simulated durable flush failure")))

    def test_actual_collector_kill_after_publication_keeps_one_link_and_allows_identical_retry(self):
        body = b'{"runId":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","outcome":"failed"}\n'
        filename = "lifecycle-" + hashlib.sha256(body).hexdigest() + ".json"
        # Exercise the real publication syscall; the fallback preserves this regression's old-helper red control.
        boundary_owner = helper if hasattr(helper, "promote_diagnostic") else helper.os
        boundary_name = "promote_diagnostic" if boundary_owner is helper else "link"
        real_publication = getattr(boundary_owner, boundary_name)
        child = os.fork()
        if child == 0:
            def killed_after_publication(*args, **kwargs):
                real_publication(*args, **kwargs)
                os.kill(os.getpid(), signal.SIGKILL)
            with patch.object(boundary_owner, boundary_name, side_effect=killed_after_publication):
                helper.write_diagnostic(self.evidence, filename, body, 1024 * 1024)
            os._exit(99)
        waited, status = os.waitpid(child, 0)
        self.assertEqual(waited, child)
        self.assertTrue(os.WIFSIGNALED(status))
        self.assertEqual(os.WTERMSIG(status), signal.SIGKILL)
        target = self.evidence / filename
        self.assertEqual(target.read_bytes(), body)
        self.assertEqual(target.stat().st_nlink, 1)
        helper.write_diagnostic(self.evidence, filename, body, 1024 * 1024)
        self.assertEqual(target.read_bytes(), body)
        self.assertFalse(list(self.evidence.glob(".diagnostic-*.tmp")))

    def test_failed_atomic_publication_cleans_temporary_bytes_and_identical_retry_succeeds(self):
        self.assert_collection_failure_can_retry(patch.object(helper, "promote_diagnostic", side_effect=OSError("simulated publication failure")))

    def test_concurrent_different_publication_is_never_overwritten(self):
        self.write_receipt()
        _, result, files = self.published_diagnostics()
        real_publication = helper.promote_diagnostic

        def concurrent_publication(directory, source, destination):
            descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(b"concurrent immutable bytes")
            real_publication(directory, source, destination)

        with patch.object(helper, "verify_tool"), patch.object(helper, "run_down", return_value=self.down_result()), patch.object(
            helper, "promote_diagnostic", side_effect=concurrent_publication
        ):
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 1)
        self.assertEqual((self.evidence / next(iter(files))).read_bytes(), b"concurrent immutable bytes")
        self.assertFalse(list(self.evidence.glob(".diagnostic-*.tmp")))
        self.assertEqual(json.loads((self.evidence / "test-result.json").read_text())["terminal"], result["terminal"])

    def test_uncreated_temporary_name_is_never_removed(self):
        self.evidence.mkdir(parents=True)
        body = b'{"runId":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}\n'
        filename = "lifecycle-" + hashlib.sha256(body).hexdigest() + ".json"
        nonce = helper.uuid.UUID(hex="0" * 32)
        sentinel = self.evidence / (".diagnostic-" + nonce.hex + ".tmp")
        sentinel.write_bytes(b"preexisting private bytes")
        sentinel.chmod(0o600)
        with patch.object(helper.uuid, "uuid4", return_value=nonce), self.assertRaises(FileExistsError):
            helper.write_diagnostic(self.evidence, filename, body, 1024 * 1024)
        self.assertEqual(sentinel.read_bytes(), b"preexisting private bytes")
        self.assertFalse((self.evidence / filename).exists())

    def test_fixed_metadata_above_one_mib_retains_the_owning_four_mib_bound(self):
        self.write_receipt()
        directory, _, _ = self.published_diagnostics()
        large = {"attachments": [], "padding": "x" * (1024 * 1024 + 17)}
        for name in ("attachments.json", "attachment-withdrawals.json"):
            path = directory / name
            path.write_text(json.dumps(large))
            path.chmod(0o600)
        with patch.object(helper, "verify_tool"), patch.object(helper, "run_down", return_value=self.down_result()):
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 0)
        for name in ("attachments.json", "attachment-withdrawals.json"):
            self.assertEqual(json.loads((self.evidence / name).read_text()), large)
        path = directory / "attachments.json"
        path.write_bytes(b" " * (4 * 1024 * 1024 + 1))
        with patch.object(helper, "verify_tool"), patch.object(helper, "run_down", return_value=self.down_result()) as cleanup:
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 1)
            cleanup.assert_called_once()

    def down_result(self, remaining=None, exit_code=0):
        resources = {
            key: [] for key in ("containerIds", "processIds", "workspaceIds", "claimIds", "discoveryFailures")
        }
        resources["unverified"] = False
        resources.update(remaining or {})
        return subprocess.CompletedProcess(
            [],
            exit_code,
            json.dumps(
                {
                    "runId": self.owner["runId"],
                    "outcome": {"exitCode": "Success" if exit_code == 0 else "TopologyOrLifecycle"},
                    "remainingResources": resources,
                }
            ),
            "",
        )

    def test_additive_owners_use_canonical_literal_arguments_and_are_recorded(self):
        with patch.object(helper, "verify_tool"), patch.object(helper, "verify_preparation"), patch.object(
            helper, "execute_integration", return_value=0
        ) as execute:
            self.assertEqual(helper.run_integration(
                self.root, "module.json", ["real"], self.receipt, self.evidence,
                owners=["tenants", "eventstore"],
            ), 0)
        command = execute.call_args.args[0]
        self.assertEqual(command[-2:], ["--with-owner=eventstore", "--with-owner=tenants"])
        self.assertIn("--mode=package", command)
        invocation = json.loads((self.evidence / "invocation.json").read_text())
        self.assertEqual(invocation["qualificationOwners"], ["eventstore", "tenants"])
        self.assertEqual(invocation["classification"], "baseline-only")

    def test_invalid_owners_refuse_before_context_paths_tool_or_evidence_effects(self):
        for owners in (["tenants", "tenants"], ["Tenants"], ["../tenants"], ["--mode=source"], ["future"], [""]):
            with self.subTest(owners=owners), patch.object(helper, "ci_context") as context, patch.object(
                helper, "checked_paths"
            ) as paths, patch.object(helper, "execute_integration") as execute:
                with self.assertRaises(ValueError):
                    helper.run_integration(self.root, "module.json", ["real"], self.receipt, self.evidence, owners=owners)
                context.assert_not_called()
                paths.assert_not_called()
                execute.assert_not_called()
                self.assertFalse(self.evidence.exists())
                self.assertFalse(self.receipt.exists())

    def test_default_invocation_has_no_owner_request_or_arguments(self):
        with patch.object(helper, "verify_tool"), patch.object(helper, "verify_preparation"), patch.object(
            helper, "execute_integration", return_value=0
        ) as execute:
            self.assertEqual(helper.run_integration(self.root, "module.json", ["real"], self.receipt, self.evidence), 0)
        self.assertFalse(any(value.startswith("--with-owner") for value in execute.call_args.args[0]))
        self.assertNotIn("qualificationOwners", json.loads((self.evidence / "invocation.json").read_text()))

    def test_no_receipt_means_no_allocation_and_does_not_invoke_tool(self):
        with patch.object(helper, "run_down") as run:
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 0)
            run.assert_not_called()
        self.assertEqual(self.cleanup_record(1)["status"], "not-allocated")

    def test_foreign_repository_run_attempt_or_job_cannot_cleanup(self):
        for key, value in (
            ("repository", "other/r"),
            ("workflowRunId", "99"),
            ("workflowAttempt", 3),
            ("jobId", "another"),
        ):
            with self.subTest(key=key), patch.object(helper, "run_down") as run:
                original = self.owner["executionContext"][key]
                self.owner["executionContext"][key] = value
                self.write_receipt()
                with self.assertRaises(ValueError):
                    helper.finalize(self.root, self.receipt, self.evidence)
                run.assert_not_called()
                self.owner["executionContext"][key] = original

    def test_mismatching_durable_owner_cannot_cleanup(self):
        self.write_receipt()
        (self.state / (self.owner["runId"] + ".json")).write_text(json.dumps(dict(self.owner, environmentId="d" * 32)))
        with self.assertRaises(ValueError), patch.object(helper, "run_down") as run:
            helper.finalize(self.root, self.receipt, self.evidence)
        run.assert_not_called()

    def test_cleanup_uses_exact_id_is_retryable_and_retains_only_safe_results(self):
        self.write_receipt()
        directory = self.state / "diagnostics" / self.owner["runId"]
        directory.mkdir(parents=True)
        (directory / "test-result.json").write_text('{"classification":"baseline-only"}')
        (directory / "test-result.json").chmod(0o600)
        (directory / "native-endpoint-credentials.json").write_text("private-key-sentinel")
        with patch.object(helper, "verify_tool"), patch.object(
            helper, "run_down", return_value=self.down_result()
        ) as run:
            for _ in range(2):
                self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 0)
            self.assertEqual(
                run.call_args.args[0], helper.TOOL + ["down", "--run-id=" + self.owner["runId"], "--output=json"]
            )
        self.assertTrue((self.evidence / "test-result.json").exists())
        self.assertNotIn("private-key-sentinel", str([p.read_text() for p in self.evidence.iterdir()]))

    def test_cleanup_keeps_leading_zeroes_in_the_exact_canonical_owner_identity(self):
        self.owner["runId"] = "00000000000000001234567890abcdef"
        self.write_receipt()
        with patch.object(helper, "verify_tool"), patch.object(
            helper, "run_down", return_value=self.down_result()
        ) as process:
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 0)
        self.assertEqual(
            process.call_args.args[0],
            helper.TOOL
            + [
                "down",
                "--run-id=00000000000000001234567890abcdef",
                "--output=json",
            ],
        )
        record = self.cleanup_record(1)
        self.assertEqual(record["result"]["runId"], self.owner["runId"])
        self.assertTrue(record["verified"])

    def test_constructor_time_cancellation_never_releases_the_tool(self):
        real = helper.subprocess.Popen

        def constructing(*args, **kwargs):
            child = real(*args, **kwargs)
            helper.signal.raise_signal(helper.signal.SIGTERM)
            return child

        with self.fake_tool("wait"), patch.object(helper, "verify_tool"), patch.object(helper, "verify_preparation"), patch.object(
            helper.subprocess, "Popen", side_effect=constructing
        ):
            self.assertEqual(
                helper.run_integration(self.root, "module.json", ["real"], self.receipt, self.evidence, timeout=60), 130
            )
        self.assertFalse((self.root / "actual-tool-args.json").exists(), "The gated tool must never start.")
        self.assertEqual(self.downs(), [], "Exact cleanup after cancellation belongs to the job finalizer.")
        execution = json.loads((self.evidence / "execution.json").read_text())
        self.assertEqual((execution["launched"], execution["cancelled"], execution["timedOut"]), (False, True, False))
        self.assertTrue(helper.process_record_path(self.receipt).exists())
        self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence, job_status="cancelled"), 0)
        self.assertEqual(self.cleanup_record(1)["status"], "not-allocated")

    @unittest.skipUnless(os.name == "posix", "The CI helper targets disposable Linux runners.")
    def test_runner_signal_to_the_step_shell_reaches_the_tool_session_and_the_finalizer_cleans_exactly(self):
        step = self.start_step("wait")
        try:
            self.wait_for(self.root / "actual-tool-ready")
            # The hosted runner signals only the step process.
            step.send_signal(signal.SIGINT)
            output, errors = step.communicate(timeout=10)
        finally:
            self.stop_step(step)
        self.assertEqual(step.returncode, 130, output + errors)
        self.assertEqual((self.root / "actual-tool-signal").read_text(), str(signal.SIGINT))
        self.assertEqual(self.downs(), [], "The helper leaves exact cleanup after cancellation to the job finalizer.")
        execution = json.loads((self.evidence / "execution.json").read_text())
        self.assertTrue(execution["cancelled"])
        self.assertEqual(execution["result"]["outcome"]["exitCode"], "Cancelled")
        finalizer = self.run_finalizer_step("cancelled")
        self.assertEqual(finalizer.returncode, 0, finalizer.stdout + finalizer.stderr)
        self.assertEqual([down["jobStatus"] for down in self.downs()], ["cancelled"])
        record = self.cleanup_record(1)
        self.assertEqual((record["status"], record["verified"]), ("completed", True))

    @unittest.skipUnless(os.name == "posix", "The CI helper targets disposable Linux runners.")
    def test_signal_before_the_receipt_never_reports_not_allocated_while_a_tool_survives(self):
        step = self.start_step("stubborn-late-receipt")
        try:
            tool = int(self.wait_for(self.root / "actual-tool-ready").read_text())
            self.assertFalse(self.receipt.exists())
            # The runner's final process-tree kill can miss a reparented tool; model the orphan directly.
            step.kill()
            step.communicate(timeout=10)
            self.assertIsNotNone(helper.process_identity(tool), "The tool must survive the step as an orphan.")
            with self.fake_tool("stubborn-late-receipt"), patch.object(helper, "SESSION_SIGNAL_WAIT_SECONDS", 0.5), patch.object(
                helper, "verify_tool"
            ):
                self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence, job_status="cancelled"), 0)
        finally:
            self.stop_step(step)
        self.assertIsNone(helper.process_identity(tool))
        self.assertTrue(self.receipt.exists(), "The orphan allocated after the step ended.")
        record = self.cleanup_record(1)
        self.assertNotEqual(record["status"], "not-allocated")
        self.assertTrue(record["verified"])
        self.assertEqual([down["jobStatus"] for down in self.downs()], ["cancelled"])

    @unittest.skipUnless(os.name == "posix", "The CI helper targets disposable Linux runners.")
    def test_a_live_orphan_cannot_hold_the_provisioning_lock_against_exact_cleanup(self):
        lock = self.root / "provisioning.lock"
        with self.fake_tool("lock-orphan", FAKE_LOCK=str(lock)), patch.object(helper, "verify_tool"), patch.object(
            helper, "verify_preparation"
        ), patch.object(helper, "SESSION_SIGNAL_WAIT_SECONDS", 0.5):
            self.assertEqual(
                helper.run_integration(self.root, "module.json", ["real"], self.receipt, self.evidence, timeout=60), 0
            )
        orphan = int((self.root / "actual-orphan-ready").read_text())
        self.assertIsNone(helper.process_identity(orphan))
        self.assertEqual([down.get("locked") for down in self.downs()], [None])
        self.assertTrue(self.cleanup_record(1)["verified"])

    def test_timeout_is_not_a_cancellation_and_is_finalized_by_the_helper(self):
        with self.fake_tool("timeout"), patch.object(helper, "verify_tool"):
            self.assertEqual(helper.execute_integration(helper.TOOL + ["test", "--ci-owner-receipt=" + str(self.receipt)],
                                                        self.root, self.receipt, self.evidence, 1), 124)
        self.assertEqual((self.root / "actual-tool-signal").read_text(), str(signal.SIGINT))
        execution = json.loads((self.evidence / "execution.json").read_text())
        self.assertEqual((execution["timedOut"], execution["cancelled"]), (True, False))
        self.assertEqual([down["jobStatus"] for down in self.downs()], [""])
        self.assertTrue(self.cleanup_record(1)["verified"])

    @unittest.skipUnless(os.name == "posix", "The CI helper targets disposable Linux runners.")
    def test_helper_timeout_kills_a_tool_that_ignores_its_interrupt(self):
        with self.fake_tool("ignore-all"), patch.object(helper, "verify_tool"), patch.object(helper, "TIMEOUT_STOP_SECONDS", 0.4):
            self.assertEqual(helper.execute_integration(helper.TOOL + ["test", "--ci-owner-receipt=" + str(self.receipt)],
                                                        self.root, self.receipt, self.evidence, 0.8), 124)
        execution = json.loads((self.evidence / "execution.json").read_text())
        self.assertEqual((execution["timedOut"], execution["cancelled"], execution["processExitCode"]),
                         (True, False, -signal.SIGKILL))
        logged = [int(line.split()[0]) for line in (self.root / "actual-tool-signals").read_text().splitlines()]
        self.assertEqual(logged, [signal.SIGINT], "A timeout interrupts the tool once, never with SIGTERM, then kills it.")

    def test_unterminated_session_refuses_every_allocation_decision(self):
        survivor = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)  # nosec B603
        try:
            self.wait_until(lambda: helper.process_identity(survivor.pid) is not None)
            helper.write_process_record(self.receipt, helper.ci_context(), survivor.pid)
            with patch.object(helper, "terminate_processes", return_value=False), patch.object(helper, "run_down") as run:
                self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence, job_status="cancelled"), 1)
                run.assert_not_called()
            self.assertEqual(self.cleanup_record(1)["status"], "allocation-unverified")
            context = dict(helper.ci_context(), jobId="another")
            record = json.loads(helper.process_record_path(self.receipt).read_text())
            helper.process_record_path(self.receipt).write_text(json.dumps(dict(record, executionContext=context)))
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 1)
            self.assertEqual(self.cleanup_record(2)["reason"], "integration-process-record-unverified")
        finally:
            survivor.kill()
            survivor.wait(timeout=10)

    def test_actual_job_cancellation_reaches_exact_down_without_rewriting_first_result(self):
        self.write_receipt()
        with patch.object(helper, "verify_tool"), patch.object(
            helper, "run_down", return_value=self.down_result()
        ) as run:
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence, job_status="cancelled"), 0)
            self.assertEqual(run.call_args.kwargs["env"]["HEXALITH_CI_JOB_STATUS"], "cancelled")
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence, job_status="cancelled"), 0)
        first, second = self.cleanup_record(1), self.cleanup_record(2)
        self.assertEqual((first["jobStatus"], second["jobStatus"]), ("cancelled", "cancelled"))
        self.assertTrue(first["verified"] and second["verified"])

    def test_finalize_cli_bridges_cancelled_job_status_and_refuses_invocation_options(self):
        self._real_helper_environment()
        self.write_receipt()
        with self.fake_tool("success"):
            base = [sys.executable, str(Path(helper.__file__).resolve()), "finalize", "--receipt", str(self.receipt),
                    "--evidence", str(self.evidence)]
            for extra in (["--owners", "tenants"], ["--timeout-seconds", "60"], ["--step-timeout-minutes", "40"],
                          ["--job-timeout-minutes", "45"], ["--job-started-epoch", str(int(time.time()))]):
                with self.subTest(extra=extra):
                    refused = subprocess.run(base + extra, cwd=self.root, env=os.environ.copy(), capture_output=True,  # nosec B603
                                             text=True, timeout=60, check=False)
                    self.assertEqual(refused.returncode, 1)
                    self.assertEqual(self.downs(), [])
            completed = subprocess.run(base + ["--job-status", "cancelled"], cwd=self.root, env=os.environ.copy(),  # nosec B603
                                       capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual([down["jobStatus"] for down in self.downs()], ["cancelled"])

    def test_unknown_discovery_or_any_owned_leftover_refuses_completion(self):
        self.write_receipt()
        for remaining in (
            {"unverified": True},
            {"processIds": [99]},
            {"containerIds": ["owned"]},
            {"workspaceIds": ["workspace:owned"]},
            {"claimIds": ["claim:owned"]},
            {"discoveryFailures": ["docker"]},
        ):
            with self.subTest(remaining=remaining), patch.object(helper, "verify_tool"), patch.object(
                helper, "run_down", return_value=self.down_result(remaining)
            ):
                self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 1)

    def test_missing_or_wrong_mode_suite_refuses_before_process(self):
        with patch.object(helper, "verify_tool"), patch.object(helper, "verify_preparation"), patch.object(
            helper.subprocess, "Popen"
        ) as process:
            for profiles in ([], ["unknown"], ["real", "real"]):
                with self.assertRaises(ValueError):
                    helper.run_integration(self.root, "module.json", profiles, self.receipt, self.evidence)
            process.assert_not_called()

    def test_execution_failure_preserved_and_finalized_after_partial_startup(self):
        with self.fake_tool("failure"), patch.object(helper, "verify_tool"), patch.object(helper, "verify_preparation"):
            self.assertEqual(
                helper.run_integration(self.root, "module.json", ["real"], self.receipt, self.evidence, timeout=60), 17
            )
        self.assertEqual([down["jobStatus"] for down in self.downs()], [""])
        execution = json.loads((self.evidence / "execution.json").read_text())
        self.assertEqual((execution["processExitCode"], execution["result"]["outcome"]["exitCode"]), (17, "ProductOrTest"))

    def test_zero_exit_counts_only_with_a_receipt_and_a_success_outcome(self):
        for scenario, expected in (("success", 0), ("success-without-receipt", 1), ("zero-not-success", 1)):
            with self.subTest(scenario=scenario):
                self.reset_job_records()
                with self.fake_tool(scenario), patch.object(helper, "verify_tool"), patch.object(helper, "verify_preparation"):
                    self.assertEqual(
                        helper.run_integration(self.root, "module.json", ["real"], self.receipt, self.evidence, timeout=60),
                        expected,
                    )

    def test_shared_runner_requires_the_release_receipt_and_digest_before_launch(self):
        private = self.runner_temp / "hexalith-native-build-case" / "prepared"
        private.mkdir(parents=True)
        path = private / "receipt.json"
        path.write_text("test-only transport fixture")
        for value, digest in (("", ""), (str(path), ""), (str(path), "A" * 64),
                              (str(private / "wrong.json"), "a" * 64),
                              (str(self.root / "receipt.json"), "a" * 64)):
            with (self.subTest(value=value, digest=digest),
                  patch.dict(os.environ, {"CI_PREPARED_NATIVE_BUILD": value, "CI_PREPARED_NATIVE_BUILD_SHA256": digest}),
                  patch.object(helper.subprocess, "Popen") as process):
                with self.assertRaises(ValueError):
                    helper.run_integration(self.root, "module.json", ["real"], self.receipt, self.evidence,
                                           prepared_native_build=True)
                process.assert_not_called()
        path.unlink()
        path.symlink_to(self.root / "outside.json")
        with patch.dict(os.environ, {"CI_PREPARED_NATIVE_BUILD": str(path), "CI_PREPARED_NATIVE_BUILD_SHA256": "a" * 64}):
            with self.assertRaises(ValueError):
                helper.prepared_release_arguments()

    def test_shared_runner_requires_matching_owned_result_and_complete_native_report(self):
        private = self.runner_temp / "hexalith-native-build-case" / "prepared"
        private.mkdir(parents=True)
        path = private / "receipt.json"
        path.write_text("test-only transport fixture")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        environment = {"CI_PREPARED_NATIVE_BUILD": str(path), "CI_PREPARED_NATIVE_BUILD_SHA256": digest}
        for case in ("exact", "missing-result", "missing-owner", "wrong-profile", "foreign-owner", "wrong-context",
                     "source-mode", "missing-report", "wrong-digest", "only-one", "duplicate-test", "skipped"):
            with self.subTest(case=case):
                self.reset_job_records()
                directory, result, _ = self.published_diagnostics()
                owner_file = directory / "owner.json"
                if case == "missing-owner":
                    owner_file.unlink(missing_ok=True)
                else:
                    owner_file.write_text(json.dumps({**self.owner, "selectedTest": {
                        "name": "another-suite" if case == "wrong-profile" else "real",
                        "mode": "package", "executor": "mtp",
                    }}))
                    owner_file.chmod(0o600)
                result["terminal"].update(outcome="passed", cause="tests-completed")
                result["diagnostics"] = [ref for ref in result["diagnostics"] if ref["id"] != "native-report"]
                outcomes = ["Passed"] if case == "only-one" else ["Passed", "NotExecuted" if case == "skipped" else "Passed"]
                rows = "".join(f'<UnitTestResult testId="{0 if case == "duplicate-test" else index}" outcome="{outcome}" />'
                               for index, outcome in enumerate(outcomes))
                count = len(outcomes)
                report = (f'<TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010">'
                          f'<Results>{rows}</Results><ResultSummary outcome="Completed">'
                          f'<Counters total="{count}" executed="{count}" passed="{count}" failed="0" />'
                          f'</ResultSummary></TestRun>').encode()
                sha = hashlib.sha256(report).hexdigest()
                report_file = directory / f"native-{sha}.trx"
                report_file.write_bytes(report if case != "wrong-digest" else report + b"\n")
                report_file.chmod(0o600)
                if case != "missing-report":
                    result["diagnostics"].append({"id": "native-report", "classification": "internal", "redacted": True,
                                                  "reference": report_file.name, "contentIdentity": "sha256:" + sha})
                if case == "foreign-owner":
                    result["bindings"]["run"]["environmentId"] = "d" * 32
                if case == "wrong-context":
                    result["bindings"]["environment"]["executionContext"] = {**self.owner["executionContext"], "jobId": "foreign"}
                if case == "source-mode":
                    result["bindings"]["environment"]["mode"] = "source"
                self.publish_result(directory, result)
                if case == "missing-result":
                    (directory / "test-result.json").unlink()
                with (patch.dict(os.environ, environment), self.fake_tool("shared-success"), patch.object(helper, "verify_tool"),
                      patch.object(helper, "verify_preparation")):
                    self.assertEqual(helper.run_integration(self.root, "module.json", ["real"], self.receipt, self.evidence,
                                                           timeout=60, prepared_native_build=True, minimum_tests=2),
                                     0 if case == "exact" else 1)
                arguments = json.loads((self.root / "actual-tool-args.json").read_text())
                self.assertIn("--mode=package", arguments)
                self.assertIn("--prepared-native-build=" + str(path), arguments)
                self.assertIn("--prepared-native-build-sha256=" + digest, arguments)
                self.assertEqual([self.owner["runId"]], [record["runId"] for record in self.downs()])

    def test_invalid_child_output_is_recorded_unverified_and_still_finalizes(self):
        with self.fake_tool("invalid-output"), patch.object(helper, "verify_tool"), patch.object(helper, "verify_preparation"):
            self.assertEqual(
                helper.run_integration(self.root, "module.json", ["real"], self.receipt, self.evidence, timeout=60), 1
            )
        execution = json.loads((self.evidence / "execution.json").read_text())
        self.assertEqual((execution["processExitCode"], execution["outputParsed"], execution["result"]), (1, False, None))
        excerpt = execution["stderr"]["excerpt"]
        self.assertIn("password <redacted>", excerpt)
        self.assertNotIn("hunter2", excerpt)
        self.assertNotIn("Q" * 48, excerpt)
        self.assertEqual(len(self.downs()), 1)

    def test_cancellation_during_execution_defers_exact_cleanup_to_the_job_finalizer(self):
        def cancel_when_ready():
            self.wait_for(self.root / "actual-tool-ready")
            os.kill(os.getpid(), signal.SIGTERM)

        canceller = threading.Thread(target=cancel_when_ready, daemon=True)
        with self.fake_tool("wait"), patch.object(helper, "verify_tool"), patch.object(helper, "verify_preparation"):
            canceller.start()
            self.assertEqual(
                helper.run_integration(self.root, "module.json", ["real"], self.receipt, self.evidence, timeout=60), 130
            )
            canceller.join(timeout=10)
        # The first runner signal reaches the whole tool session as an interrupt.
        self.assertEqual((self.root / "actual-tool-signal").read_text(), str(signal.SIGINT))
        self.assertEqual(self.downs(), [])
        self.assertEqual(json.loads((self.evidence / "execution.json").read_text())["result"]["outcome"]["exitCode"], "Cancelled")

    def test_missing_package_preparation_refuses_before_process(self):
        with patch.object(helper, "verify_tool"), patch.object(helper.subprocess, "Popen") as process, patch.dict(
            os.environ, {"Configuration": ""}
        ):
            with self.assertRaises(ValueError):
                helper.run_integration(self.root, "module.json", ["real"], self.receipt, self.evidence)
            process.assert_not_called()

    def test_evidence_refuses_parent_traversal_and_foreign_roots_before_creating_directories(self):
        for destination in (self.root / "foreign", self.evidence / ".." / "escape"):
            with self.subTest(destination=destination), self.assertRaises(ValueError):
                helper.write_evidence(destination, "execution.json", {})
            with self.subTest(cleanup=destination), self.assertRaises(ValueError):
                helper.write_cleanup_record(destination, {})
        self.assertFalse((self.root / "foreign").exists())
        self.assertFalse((self.root / "TestResults").exists())

    def test_evidence_rejects_a_symlinked_ancestor_and_an_unlisted_filename(self):
        outside = self.root / "outside"
        outside.mkdir()
        (self.root / "TestResults").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            helper.write_evidence(self.evidence, "execution.json", {})
        with self.assertRaises(ValueError):
            helper.write_evidence(self.evidence, "../sentinel.json", {})
        with self.assertRaises(ValueError):
            helper.write_evidence(self.evidence, "cleanup.json", {})
        self.assertEqual(list(outside.iterdir()), [])

    def test_evidence_refuses_file_links_without_truncating_the_external_file(self):
        self.evidence.mkdir(parents=True)
        sentinel = self.root / "sentinel.json"
        sentinel.write_text("original")
        target = self.evidence / "execution.json"
        for hard_link in (False, True):
            with self.subTest(hard_link=hard_link):
                if hard_link:
                    os.link(sentinel, target)
                else:
                    target.symlink_to(sentinel)
                with self.assertRaises((OSError, ValueError)):
                    helper.write_evidence(self.evidence, "execution.json", {})
                self.assertEqual(sentinel.read_text(), "original")
                target.unlink()

    def test_evidence_publication_is_atomic_and_each_down_attempt_keeps_its_record(self):
        helper.write_evidence(self.evidence, "execution.json", {"first": True})
        with patch.object(helper.os, "replace", side_effect=OSError(errno.EIO, "interrupted")):
            with self.assertRaises(OSError):
                helper.write_evidence(self.evidence, "execution.json", {"second": True})
        self.assertEqual(json.loads((self.evidence / "execution.json").read_text()), {"first": True})
        self.assertEqual([path.name for path in self.evidence.iterdir() if path.name.startswith(".evidence-")], [])
        self.assertEqual(helper.write_cleanup_record(self.evidence, {"attempt": 1}), "cleanup-1.json")
        self.assertEqual(helper.write_cleanup_record(self.evidence, {"attempt": 2}), "cleanup-2.json")
        self.assertEqual(self.cleanup_record(1), {"attempt": 1})
        with self.assertRaises(ValueError):
            helper.write_cleanup_record(self.evidence, {}, "cleanup.json")

    def test_receipt_must_stay_under_actual_runner_temp_without_link_ancestors(self):
        foreign = self.root / "foreign"
        foreign.mkdir()
        link = self.runner_temp / "link"
        link.symlink_to(foreign, target_is_directory=True)
        for receipt in (foreign / "owner.json", link / "owner.json", self.runner_temp / ".." / "owner.json"):
            with self.subTest(receipt=receipt), patch.object(helper, "run_down") as tool:
                with self.assertRaises(ValueError):
                    helper.finalize(self.root, receipt, self.evidence)
                tool.assert_not_called()
        self.assertFalse((foreign / "owner.json").exists())

    def test_declared_dash_control_or_unicode_profile_cannot_turn_into_a_tool_option(self):
        for profile in ("--mode=source", "-x", "real\n--output=xml", "réal", "r١", "r" * 64):
            document = {"modules": [{"tests": [{"name": profile, "mode": "package"}]}]}
            (self.root / "module.json").write_text(json.dumps(document))
            with self.subTest(profile=profile), patch.object(helper.subprocess, "Popen") as child:
                with self.assertRaises(ValueError):
                    helper.run_integration(self.root, "module.json", [profile], self.receipt, self.evidence)
                child.assert_not_called()

    def test_fixed_job_receipt_rejects_a_different_name_and_a_canonical_symlink(self):
        alternate = self.runner_temp / "alternate.json"
        original = json.dumps(self.owner)
        alternate.write_text(original)
        with patch.object(helper, "run_down") as process:
            with self.assertRaises(ValueError):
                helper.finalize(self.root, alternate, self.evidence)
            self.receipt.symlink_to(alternate)
            with self.assertRaises(ValueError):
                helper.finalize(self.root, self.receipt, self.evidence)
            process.assert_not_called()
        self.assertEqual(alternate.read_text(), original)
        self.assertFalse(self.evidence.exists())

    def test_digit_shorthand_keeps_owner_attempt_and_version_identities_ascii_only(self):
        self.owner["runId"] = "a" * 31 + "١"
        self.write_receipt()
        context = helper.ci_context()
        with self.assertRaises(ValueError):
            helper.receipt_owner(self.receipt, context)
        with patch.dict(os.environ, {"GITHUB_RUN_ATTEMPT": "1٢"}):
            with self.assertRaises(ValueError):
                helper.ci_context()
        configuration = self.root / ".config"
        configuration.mkdir()
        tool = {"version": "9.9.٩", "rollForward": False, "commands": ["hexalith-module"]}
        (configuration / "dotnet-tools.json").write_text(
            json.dumps({"isRoot": True, "tools": {"hexalith.builds.module.cli": tool}})
        )
        with patch.object(helper.subprocess, "run") as process:
            with self.assertRaises(ValueError):
                helper.verify_tool(self.root)
            process.assert_not_called()

    def test_manifest_looking_like_an_option_is_bound_to_one_literal_manifest_value(self):
        manifest = "--mode=source.json"
        (self.root / manifest).write_text((self.root / "module.json").read_text())
        with self.fake_tool("success"), patch.object(helper, "verify_tool"), patch.object(helper, "verify_preparation"):
            self.assertEqual(helper.run_integration(self.root, manifest, ["real"], self.receipt, self.evidence, timeout=60), 0)
        self.assertEqual(
            json.loads((self.root / "actual-tool-args.json").read_text()),
            helper.TOOL[1:]
            + [
                "test",
                "--manifest=" + str(self.root / manifest),
                "--mode=package",
                "--ci-owner-receipt=" + str(self.receipt),
                "--output=json",
                "--profile=real",
            ],
        )
        # The tool runs in its own recorded session with an empty standard input.
        self.assertEqual(json.loads((self.root / "actual-tool-stdin.json").read_text()), "")
        record = json.loads(helper.process_record_path(self.receipt).read_text())
        self.assertEqual(record["pid"], record["session"])
        self.assertEqual(record["executionContext"], helper.ci_context())

    def test_preparation_binds_release_and_actual_package_mapping(self):
        workspace = self.root / "prepared"
        imports = workspace / "source-mapping"
        imports.mkdir(parents=True)
        digest = "d" * 64
        environment = {key: str(imports / filename) for key, filename in helper._prepare.IMPORTS.items()}
        environment.update(Configuration="Release", HEXALITH_SOURCE_MAPPING_HASH=digest)
        for path in environment.values():
            if path.startswith(str(imports)):
                Path(path).write_text("<Project />")
        metadata = imports / "mapping.json"
        metadata.write_text(json.dumps({"Mode": "package", "HasGit": True, "ContentHash": digest}))
        with patch.dict(os.environ, environment):
            helper.verify_preparation()
            metadata.write_text(json.dumps({"Mode": "source", "HasGit": True, "ContentHash": digest}))
            with self.assertRaises(ValueError):
                helper.verify_preparation()

    def test_passing_execution_requires_verified_cleanup(self):
        with self.fake_tool("success"), patch.object(helper, "verify_tool"), patch.object(helper, "verify_preparation"), patch.object(
            helper, "finalize", return_value=1
        ):
            self.assertEqual(
                helper.run_integration(self.root, "module.json", ["real"], self.receipt, self.evidence, timeout=60), 1
            )

    def test_cleanup_verification_requires_exit_owner_and_success(self):
        result = json.loads(self.down_result().stdout)
        self.assertTrue(helper.cleanup_verified(self.down_result(), result, self.owner))
        for completed, changed in (
            (self.down_result(exit_code=3), result),
            (self.down_result(), dict(result, runId="f" * 32)),
            (self.down_result(), dict(result, outcome={"exitCode": "TopologyOrLifecycle"})),
            (self.down_result(), dict(result, outcome="Success")),
            (self.down_result(), dict(result, remainingResources=[])),
            (self.down_result(), ["not", "an", "object"]),
        ):
            with self.subTest(changed=changed):
                self.assertFalse(helper.cleanup_verified(completed, changed, self.owner))

    def test_receipt_and_durable_metadata_refuse_unsafe_entries(self):
        self.write_receipt()
        targets = [self.receipt, self.state / (self.owner["runId"] + ".json"),
                   self.state / "diagnostics" / self.owner["runId"] / "owner.json"]
        for target in targets:
            target.parent.mkdir(parents=True, exist_ok=True)
            for fault in ("symlink", "hardlink", "permissions", "fifo", "directory", "conflicting-owner"):
                with self.subTest(target=target.name, fault=fault):
                    target.unlink(missing_ok=True)
                    original = self.runner_temp / "original.json"
                    original.write_text(json.dumps(self.owner)); original.chmod(0o600)
                    if fault == "symlink": target.symlink_to(original)
                    elif fault == "hardlink": os.link(original, target)
                    elif fault == "fifo": os.mkfifo(target, 0o600)
                    elif fault == "directory": target.mkdir()
                    else:
                        document = dict(self.owner)
                        if fault == "conflicting-owner": document["attemptId"] = "f" * 32
                        target.write_text(json.dumps(document)); target.chmod(0o644 if fault == "permissions" else 0o600)
                    try:
                        if target == self.receipt and fault == "conflicting-owner":
                            continue  # The receipt itself supplies identity; durable records establish conflicts.
                        if fault == "fifo":
                            program = ("import importlib.util,json,sys; from pathlib import Path; "
                                       "s=importlib.util.spec_from_file_location('owner',sys.argv[1]); "
                                       "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                                       "m.receipt_owner(Path(sys.argv[2]),json.loads(sys.argv[3]))")
                            result = subprocess.run([sys.executable, "-c", program, helper.__file__, str(self.receipt),
                                                     json.dumps(helper.ci_context())], capture_output=True, text=True, timeout=3, check=False)
                            self.assertNotEqual(result.returncode, 0)
                            self.assertIn("ValueError", result.stderr)
                        else:
                            with self.assertRaises((ValueError, OSError)):
                                helper.receipt_owner(self.receipt, helper.ci_context())
                    finally:
                        if target.is_dir(): target.rmdir()
                        else: target.unlink()
                        original.unlink()
            if target == self.receipt: self.write_receipt()

    def test_validation_uses_admitted_receipt_bytes_after_path_swap(self):
        self.write_receipt()
        read = helper.read_private_artifact
        def swap_after_admission(directory, name, maximum):
            body = read(directory, name, maximum)
            self.receipt.unlink()
            self.receipt.write_text(json.dumps(dict(self.owner, attemptId="f" * 32)))
            return body
        with patch.object(helper, "read_private_artifact", side_effect=swap_after_admission):
            self.assertEqual(helper.receipt_owner(self.receipt, helper.ci_context()), self.owner)

    def test_durable_metadata_validation_keeps_its_admitted_bytes_after_swaps(self):
        self.write_receipt()
        for target in (self.state / (self.owner["runId"] + ".json"),
                       self.state / "diagnostics" / self.owner["runId"] / "owner.json"):
            with self.subTest(target=target.name):
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps(self.owner)); target.chmod(0o600)
                read = helper.read_private_artifact
                def swap_after_admission(directory, name, maximum):
                    body = read(directory, name, maximum)
                    if name == target.name:
                        target.unlink()
                        target.write_text(json.dumps(dict(self.owner, environmentId="f" * 32))); target.chmod(0o600)
                    return body
                with patch.object(helper, "read_private_artifact", side_effect=swap_after_admission):
                    self.assertEqual(helper.receipt_owner(self.receipt, helper.ci_context()), self.owner)
                target.unlink()

    def test_receipt_and_metadata_ancestor_replacements_are_bound_to_held_admission(self):
        for role in ("receipt", "run-metadata", "diagnostic-metadata"):
            for boundary in ("before-open", "after-open", "after-admission"):
                for replacement in ("link", "conflicting-directory"):
                    with self.subTest(role=role, boundary=boundary, replacement=replacement):
                        self.write_receipt()
                        metadata = [self.state / (self.owner["runId"] + ".json"),
                                    self.state / "diagnostics" / self.owner["runId"] / "owner.json"]
                        for record in metadata:
                            record.parent.mkdir(parents=True, exist_ok=True)
                            record.write_text(json.dumps(self.owner)); record.chmod(0o600)
                        target = self.receipt if role == "receipt" else metadata[0 if role == "run-metadata" else 1]
                        parent = target.parent
                        identity = parent.stat().st_ino
                        retained = parent.with_name(parent.name + "-held")
                        foreign = self.root / "foreign-ancestor"
                        foreign.mkdir(mode=0o700)
                        conflict = json.dumps(dict(self.owner, attemptId="f" * 32))
                        (foreign / target.name).write_text(conflict); (foreign / target.name).chmod(0o600)
                        swapped = False
                        def swap():
                            nonlocal swapped
                            if swapped: return
                            swapped = True
                            parent.rename(retained)
                            if replacement == "link": parent.symlink_to(foreign, target_is_directory=True)
                            else:
                                parent.mkdir(mode=0o700)
                                (parent / target.name).write_text(conflict); (parent / target.name).chmod(0o600)
                        original_open = helper.os.open
                        def open_component(name, flags, *arguments, **keywords):
                            selected = name == parent.name and flags & os.O_DIRECTORY and "dir_fd" in keywords
                            if selected and boundary == "before-open": swap()
                            descriptor = original_open(name, flags, *arguments, **keywords)
                            if selected and boundary == "after-open": swap()
                            return descriptor
                        original_read = helper.read_private_artifact
                        def read_admitted(directory, name, maximum):
                            body = original_read(directory, name, maximum)
                            if boundary == "after-admission" and name == target.name and os.fstat(directory).st_ino == identity: swap()
                            return body
                        try:
                            with patch.object(helper.os, "open", side_effect=open_component), \
                                 patch.object(helper, "read_private_artifact", side_effect=read_admitted):
                                if boundary == "before-open" or role == "run-metadata" and replacement == "link":
                                    # The second metadata path must independently refuse a linked state ancestor.
                                    with self.assertRaises((OSError, ValueError)):
                                        helper.receipt_owner(self.receipt, helper.ci_context())
                                else:
                                    self.assertEqual(helper.receipt_owner(self.receipt, helper.ci_context()), self.owner)
                            self.assertTrue(swapped, "The selected ancestor boundary must actually execute.")
                            self.assertEqual((parent / target.name).read_text(), conflict)
                        finally:
                            if swapped:
                                if parent.is_symlink(): parent.unlink()
                                else: shutil.rmtree(parent)
                                retained.rename(parent)
                            shutil.rmtree(foreign)

    def test_receipt_with_a_foreign_state_directory_refuses(self):
        foreign = self.root / "foreign-state"
        foreign.mkdir()
        self.owner["stateDirectory"] = str(foreign)
        self.write_receipt()
        with self.assertRaises(ValueError):
            helper.receipt_owner(self.receipt, helper.ci_context())
        with patch.object(helper, "run_down") as run, self.assertRaises(ValueError):
            helper.finalize(self.root, self.receipt, self.evidence)
        run.assert_not_called()

    def test_down_timeout_malformed_or_non_json_output_is_unverified_and_still_retains(self):
        self.write_receipt()
        self.published_diagnostics()
        expired = subprocess.TimeoutExpired(["down"], 150, output="", stderr="token=abcdef stalled")
        cases = (
            ("timed-out", expired),
            ("non-json", subprocess.CompletedProcess([], 0, "not json", "")),
            ("malformed", subprocess.CompletedProcess([], 0, json.dumps({"runId": self.owner["runId"], "outcome": "Success",
                                                                         "remainingResources": []}), "")),
        )
        for number, (name, outcome) in enumerate(cases, start=1):
            with self.subTest(name=name), patch.object(helper, "verify_tool"), patch.object(
                helper, "run_down", side_effect=[outcome] if isinstance(outcome, Exception) else None,
                return_value=None if isinstance(outcome, Exception) else outcome,
            ):
                self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 1)
                record = self.cleanup_record(number)
                self.assertFalse(record["verified"])
                self.assertTrue((self.evidence / "test-result.json").exists())
                if name == "timed-out":
                    self.assertEqual(record["status"], "timed-out")
                    self.assertNotIn("abcdef", record["stderr"]["excerpt"])
                else:
                    self.assertEqual(record["outputParsed"], name == "malformed")

    def test_malformed_published_result_is_a_classified_retention_refusal(self):
        self.write_receipt()
        directory = self.state / "diagnostics" / self.owner["runId"]
        directory.mkdir(parents=True)
        (directory / "test-result.json").write_text("[1, 2]")
        (directory / "test-result.json").chmod(0o600)
        with patch.object(helper, "verify_tool"), patch.object(helper, "run_down", return_value=self.down_result()):
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 1)
        self.assertTrue(self.cleanup_record(1)["verified"])

    @unittest.skipUnless(os.name == "posix", "The CI helper targets disposable Linux runners.")
    def test_runner_cancellation_reaches_only_the_tool_so_withdrawal_precedes_every_composed_stop(self):
        step = self.start_step("muxer-apphost")
        try:
            self.wait_for(self.root / "actual-tool-ready")
            # The hosted runner signals only the step process; the composed AppHost shares the tool's group.
            step.send_signal(signal.SIGINT)
            output, errors = step.communicate(timeout=20)
        finally:
            self.stop_step(step)
        self.assertEqual(step.returncode, 130, output + errors)
        self.assertEqual((self.root / "actual-tool-signal").read_text(), str(signal.SIGINT))
        withdrawn = int((self.root / "actual-withdrawn").read_text())
        number, observed = (self.root / "actual-apphost-signal").read_text().split()
        self.assertEqual(int(number), signal.SIGTERM, "Only the tool's own stop may reach the AppHost.")
        self.assertGreaterEqual(int(observed), withdrawn, "No signal may reach a composed process before withdrawal.")
        finalizer = self.run_finalizer_step("cancelled")
        self.assertEqual(finalizer.returncode, 0, finalizer.stdout + finalizer.stderr)
        self.assertEqual((self.latest_cleanup()["status"], self.latest_cleanup()["verified"]), ("completed", True))

    @unittest.skipUnless(os.name == "posix", "The CI helper targets disposable Linux runners.")
    def test_finalizer_leaves_an_owned_surviving_apphost_to_the_exact_down(self):
        step = self.start_step("owned-survivor")
        try:
            output, errors = step.communicate(timeout=30)
        finally:
            self.stop_step(step)
        self.assertEqual(step.returncode, 1, output + errors)
        [down] = self.downs()
        self.assertTrue(down["appHostAlive"], "The exact down must find the owned AppHost still alive.")
        self.assertTrue(down["appHostChildAlive"], "An untagged descendant of the owned AppHost is owned too.")
        number, observed = (self.root / "actual-apphost-signal").read_text().split()
        self.assertEqual(int(number), signal.SIGTERM)
        self.assertGreaterEqual(int(observed), down["startedAtNs"], "Nothing may signal the owned AppHost before the down.")
        self.assertFalse((self.root / "actual-apphost-alive").exists())

    @unittest.skipUnless(os.name == "posix", "The CI helper targets disposable Linux runners.")
    def test_cancellation_escalates_on_a_tool_that_ignores_interrupt_and_terminate(self):
        for runner_signals in (1, 2):
            with self.subTest(runner_signals=runner_signals), self.fake_tool("ignore-all"), patch.object(
                helper, "CANCELLATION_ESCALATION_SECONDS", 0.6
            ), patch.object(helper, "CANCELLATION_FINAL_SECONDS", 1.2), tempfile.TemporaryFile() as output, \
                    tempfile.TemporaryFile() as errors:
                self.reset_job_records()
                session = helper.ToolSession()
                session.launch(helper.TOOL + ["test", "--ci-owner-receipt=" + str(self.receipt)], self.root, self.receipt,
                               helper.ci_context(), output, errors)
                self.wait_for(self.root / "actual-tool-ready")
                started = time.monotonic()
                for _ in range(runner_signals):
                    session.handle(signal.SIGINT, None)
                self.assertFalse(session.wait(30))
                self.assertEqual(session.child.returncode, -signal.SIGKILL)
                logged = [line.split() for line in (self.root / "actual-tool-signals").read_text().splitlines()]
                self.assertEqual([int(number) for number, _ in logged], [signal.SIGINT, signal.SIGTERM])
                terminated = float(logged[1][1]) - started
                if runner_signals == 2:
                    self.assertLess(terminated, 0.45, "A second runner signal escalates to SIGTERM at once.")
                else:
                    self.assertGreaterEqual(terminated, 0.6, "SIGTERM waits for the in-grace escalation time.")

    @unittest.skipUnless(os.name == "posix", "The CI helper targets disposable Linux runners.")
    def test_a_reused_or_other_boot_session_is_never_signalled(self):
        survivor = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)  # nosec B603
        try:
            self.wait_until(lambda: helper.process_identity(survivor.pid) is not None)
            exact = {"session": survivor.pid, "startTime": helper.process_identity(survivor.pid)["startTime"],
                     "bootId": helper.boot_identity()}
            self.assertIn(survivor.pid, helper.tool_processes(exact))
            for name, record in (("start-time", dict(exact, startTime=str(int(exact["startTime"]) + 1))),
                                 ("boot", dict(exact, bootId="another-boot"))):
                with self.subTest(name=name):
                    self.assertEqual(helper.session_processes(record), {})
                    self.assertEqual(helper.tool_processes(record), {})
                    self.assertEqual(helper.unowned_survivors(record, self.owner["runId"]), {})
                    self.assertTrue(helper.terminate_processes(lambda: helper.session_processes(record), survivor.pid,
                                                               wait=0.2))
                    if name == "start-time":
                        helper.signal_processes({survivor.pid: record["startTime"]}, survivor.pid, signal.SIGKILL)
                    time.sleep(0.1)
                    self.assertIsNone(survivor.poll(), "An unrelated session must never be signalled.")
        finally:
            survivor.kill()
            survivor.wait(timeout=10)

    def test_a_failed_cleanup_record_never_prevents_the_exact_down(self):
        self.write_receipt()
        original = helper.write_cleanup_record
        for failing, failure in ((1, OSError(errno.ENOSPC, "no space")), (1, ValueError("evidence path refused")),
                                 (3, OSError(errno.EIO, "final verified record lost"))):
            calls = []

            def selected_write_fails(*args, **kwargs):
                calls.append(args)
                if len(calls) == failing:
                    raise failure
                return original(*args, **kwargs)

            with self.subTest(write=failing, failure=type(failure).__name__), patch.object(helper, "verify_tool"), patch.object(
                helper, "write_cleanup_record", side_effect=selected_write_fails
            ), patch.object(helper, "run_down", return_value=self.down_result()) as down:
                self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 1,
                                 "Unrecorded cleanup stays non-success.")
                down.assert_called_once()
                if failing == 3:
                    record = self.latest_cleanup()
                    self.assertEqual((record["status"], record["verified"]), ("completed", False),
                                     "A lost final write leaves the unverified observation, never a verified record.")

    def test_stderr_is_redacted_before_the_excerpt_and_across_joined_keywords(self):
        straddling = "plain " * 1000 + "\ntoken=" + "v1 " * 3000
        frame = "at Engine.RecordOwnerStatusAsync(String runId, CancellationToken cancellationToken) in /src/Engine.cs:line 626"
        record = helper.stderr_record(straddling + "\nDB_PASSWORD=hunter2\nAPI-TOKEN: abc\ndbPassword=camel1\n"
                                      "clientSecret=camel2\naccessToken=camel3\nsecretKey=camel4\npasswordHash=camel5\n"
                                      "tokenValue=camel6\nClientSecretValue=camel7\n" + frame + "\nplain line\n")
        self.assertNotIn("v1", record["excerpt"])
        self.assertNotIn("hunter2", record["excerpt"])
        self.assertNotIn("abc", record["excerpt"])
        for value in ("camel1", "camel2", "camel3", "camel4", "camel5", "camel6", "camel7"):
            self.assertNotIn(value, record["excerpt"])
        self.assertIn(frame, record["excerpt"], "A CancellationToken stack frame keeps its file and line.")
        self.assertIn("plain line", record["excerpt"])
        self.assertTrue(record["truncated"])

    def test_non_utf8_down_output_and_a_missing_tool_are_unverified_and_still_retain(self):
        self.write_receipt()
        self.published_diagnostics()
        with self.fake_tool("binary-down"), patch.object(helper, "verify_tool"):
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 1)
        record = self.cleanup_record(1)
        self.assertEqual((record["status"], record["outputParsed"], record["verified"]), ("completed", False, False))
        self.assertTrue((self.evidence / "test-result.json").exists())
        (self.evidence / "test-result.json").unlink()
        self._real_helper_environment()
        empty = self.root / "no-dotnet"
        empty.mkdir()
        with patch.dict(os.environ, {"PATH": str(empty)}):
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 1)
        record = self.cleanup_record(2)
        self.assertEqual((record["status"], record["reason"], record["verified"]), ("tool-unavailable", "FileNotFoundError", False))
        self.assertTrue((self.evidence / "test-result.json").exists(), "Declared diagnostics are retained without the tool.")
        # A verified tool whose exact down still cannot start is unverified cleanup too.
        (self.evidence / "test-result.json").unlink()
        with patch.object(helper, "verify_tool"), patch.object(helper, "run_down", side_effect=FileNotFoundError("dotnet")):
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 1)
        record = self.cleanup_record(3)
        self.assertEqual((record["status"], record["reason"], record["verified"]), ("tool-unavailable", "FileNotFoundError", False))
        self.assertTrue((self.evidence / "test-result.json").exists(), "An exact down that cannot start still retains diagnostics.")
        # A tool manifest that cannot be verified (for example `"tools": []`) is classified the same way.
        (self.evidence / "test-result.json").unlink()
        with patch.object(helper, "verify_tool", side_effect=AttributeError("tools")):
            self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence), 1)
        record = self.cleanup_record(4)
        self.assertEqual((record["status"], record["reason"], record["verified"]), ("tool-unavailable", "AttributeError", False))
        self.assertTrue((self.evidence / "test-result.json").exists(), "An unverifiable tool still retains diagnostics.")

    @unittest.skipUnless(os.name == "posix", "The CI helper targets disposable Linux runners.")
    def test_a_timed_out_down_leaves_no_orphan_in_its_session(self):
        marker = self.root / "actual-down-grandchild"
        code = ("import subprocess, sys, time\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                "open(sys.argv[1], 'w').write(str(child.pid))\n"
                "time.sleep(60)\n")
        with self.assertRaises(subprocess.TimeoutExpired):
            helper.run_down([sys.executable, "-c", code, str(marker)], cwd=self.root, env=os.environ.copy(), timeout=0.6)
        grandchild = int(marker.read_text())
        self.wait_until(lambda: helper.process_identity(grandchild) is None)

    def test_timeout_derives_from_the_step_and_the_job_remaining_time(self):
        now = 2_000_000_000.0
        reserve = helper.STEP_RESERVE_SECONDS
        self.assertEqual(helper.derived_timeout(40, 360, int(now) - 10, now=now), 40 * 60 - reserve)
        started = int(now) - 8 * 60
        expected = int(started - helper.JOB_SETUP_ALLOWANCE_SECONDS + 45 * 60 - now - reserve - helper.FINALIZER_STEP_SECONDS)
        self.assertEqual(helper.derived_timeout(40, 45, started, now=now), expected)
        # The timeout path and the always() finalizer both still end before the job deadline.
        job_deadline = started - helper.JOB_SETUP_ALLOWANCE_SECONDS + 45 * 60
        self.assertLessEqual(now + expected + reserve + helper.FINALIZER_STEP_SECONDS, job_deadline)
        for started, minutes in ((int(now) - 40 * 60, 45), (int(now) + 60, 45), (int(now) - 46 * 60, 45)):
            with self.subTest(started=started), self.assertRaises(ValueError):
                helper.derived_timeout(40, minutes, started, now=now)
        for invalid in (0, -1, True, 1.5):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                helper.derived_timeout(invalid, 45, int(now), now=now)

    def test_an_exhausted_job_budget_refuses_before_any_allocation(self):
        with self.fake_tool("success"):
            environment = self._real_helper_environment()
            base = [sys.executable, str(Path(helper.__file__).resolve()), "run", "--manifest", "module.json", "--profiles",
                    "real", "--receipt", str(self.receipt), "--evidence", str(self.evidence)]
            exhausted = ["--step-timeout-minutes", "40", "--job-timeout-minutes", "45", "--job-started-epoch",
                         str(int(time.time()) - 41 * 60)]
            cases = ((exhausted, "cannot hold the minimum integration timeout"),
                     (exhausted + ["--timeout-seconds", "600"], "derive the integration timeout from all"),
                     (exhausted[:4], "derive the integration timeout from all"))
            for extra, reason in cases:
                with self.subTest(extra=extra):
                    refused = subprocess.run(base + extra, cwd=self.root, env=environment, capture_output=True,  # nosec B603
                                             text=True, timeout=60, check=False)
                    self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                    self.assertIn(reason, refused.stderr)
                    self.assertFalse((self.root / "actual-tool-args.json").exists())
                    self.assertFalse(self.receipt.exists() or helper.process_record_path(self.receipt).exists())
                    self.assertFalse((self.evidence / "invocation.json").exists())

    def test_the_v2_step_passes_its_derived_budget_into_the_invocation(self):
        started = int(time.time()) - 300
        latest = helper.derived_timeout(40, 45, started, now=time.time())
        step = self.start_step("success", JOB_STARTED_EPOCH=str(started))
        output, errors = step.communicate(timeout=60)
        earliest = helper.derived_timeout(40, 45, started, now=time.time())
        self.assertEqual(step.returncode, 0, output + errors)
        invocation = json.loads((self.evidence / "invocation.json").read_text())
        self.assertIsInstance(invocation["timeoutSeconds"], int)
        # The exact derived value for this step's inputs, bracketed by the derivation before and after the step ran.
        self.assertTrue(earliest <= invocation["timeoutSeconds"] <= latest, (earliest, invocation["timeoutSeconds"], latest))

    @unittest.skipUnless(os.name == "posix", "The CI helper targets disposable Linux runners.")
    def test_helper_timeout_interrupts_the_tool_so_withdrawal_precedes_every_composed_stop(self):
        with self.fake_tool("muxer-apphost"), patch.object(helper, "verify_tool"):
            code = helper.execute_integration(helper.TOOL + ["test", "--ci-owner-receipt=" + str(self.receipt)],
                                              self.root, self.receipt, self.evidence, 1.5)
        self.assertEqual(code, 124)
        self.assertEqual((self.root / "actual-tool-signal").read_text(), str(signal.SIGINT))
        withdrawn = int((self.root / "actual-withdrawn").read_text())
        number, observed = (self.root / "actual-apphost-signal").read_text().split()
        self.assertEqual(int(number), signal.SIGTERM, "Only the tool's own stop may reach the AppHost.")
        self.assertGreaterEqual(int(observed), withdrawn, "No signal may reach a composed process before withdrawal.")
        execution = json.loads((self.evidence / "execution.json").read_text())
        self.assertEqual((execution["timedOut"], execution["cancelled"]), (True, False))

    @unittest.skipUnless(os.name == "posix", "The CI helper targets disposable Linux runners.")
    def test_a_tool_orphaned_by_its_muxer_is_stopped_before_any_not_allocated_decision(self):
        marker = self.root / "actual-orphan-tool"
        code = ("import json, os, pathlib, signal, subprocess, sys, time\n"
                "receipt, marker, owner, late = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), sys.argv[3], sys.argv[4]\n"
                "child = os.fork()\n"
                "if child == 0:\n"
                "    def stop(signum, frame):\n"
                "        if late == 'late':\n"
                "            receipt.write_text(owner); receipt.chmod(0o600)\n"
                "        os._exit(0)\n"
                "    signal.signal(signal.SIGINT, stop)\n"
                "    marker.write_text(str(os.getpid()))\n"
                "    while True:\n"
                "        time.sleep(0.02)\n"
                "sys.stdin.readline()\n")
        for late in ("none", "late"):
            with self.subTest(late=late):
                self.reset_job_records()
                leader = subprocess.Popen([sys.executable, "-c", code, str(self.receipt), str(marker), json.dumps(self.owner), late],  # nosec B603
                                          stdin=subprocess.PIPE, start_new_session=True)
                # write_text creates the marker before it writes the pid, so wait for the content itself.
                self.wait_until(lambda: marker.exists() and marker.read_text().strip())
                tool = int(marker.read_text())
                helper.write_process_record(self.receipt, helper.ci_context(), leader.pid)
                leader.communicate(b"exit\n", timeout=10)
                self.assertIsNotNone(helper.process_identity(tool), "The tool must outlive its muxer.")
                with patch.object(helper, "SESSION_SIGNAL_WAIT_SECONDS", 0.5), patch.object(helper, "verify_tool"), patch.object(
                    helper, "run_down", return_value=self.down_result()
                ) as down:
                    self.assertEqual(helper.finalize(self.root, self.receipt, self.evidence, job_status="cancelled"), 0)
                self.wait_until(lambda: helper.process_identity(tool) is None)
                statuses = [json.loads(path.read_text())["status"] for path in self.evidence.glob("cleanup-*.json")]
                if late == "late":
                    self.assertNotIn("not-allocated", statuses, "A receipt written while stopping requires the exact down.")
                    down.assert_called_once()
                    self.assertIn("--run-id=" + self.owner["runId"], down.call_args.args[0], "The down targets the late receipt's owner.")
                    self.assertEqual((self.latest_cleanup()["status"], self.latest_cleanup()["verified"]), ("completed", True))
                else:
                    self.assertEqual(statuses, ["not-allocated"])
                    down.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "The CI helper targets disposable Linux runners.")
    def test_a_timed_out_down_never_waits_on_a_descendant_in_another_process_group(self):
        marker = self.root / "actual-detached-descendant"
        code = ("import subprocess, sys, time\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)\n"
                "open(sys.argv[1], 'w').write(str(child.pid))\n"
                "sys.stderr.write('down stalled: lock held\\n')\n"
                "sys.stderr.flush()\n"
                "time.sleep(60)\n")
        started = time.monotonic()
        try:
            with patch.object(helper, "POST_KILL_WAIT_SECONDS", 0.4), self.assertRaises(subprocess.TimeoutExpired) as raised:
                helper.run_down([sys.executable, "-c", code, str(marker)], cwd=self.root, env=os.environ.copy(), timeout=0.6)
            self.assertLess(time.monotonic() - started, 15)
            self.assertIn(b"down stalled: lock held", raised.exception.stderr, "Stderr read before the abandoned wait is kept.")
            self.assertTrue(marker.exists() and marker.read_text().strip(), "The escaped descendant must hold the pipes here.")
        finally:
            descendant = marker.read_text().strip() if marker.exists() else ""
            if descendant:
                try:
                    os.kill(int(descendant), signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_owner_slot_receipt_allowlist_accepts_only_canonical_profile_slots(self):
        valid_slot = helper.owner_slot_receipt(self.runner_temp, "lifecycle-package")
        self.assertEqual(valid_slot, self.runner_temp / "hexalith-ci-owners" / "lifecycle-package" / "hexalith-ci-owner.json")
        _, checked, _ = helper.checked_paths(self.root, valid_slot, self.evidence)
        self.assertEqual(checked, valid_slot)
        _, checked_legacy, _ = helper.checked_paths(self.root, self.receipt, self.evidence)
        self.assertEqual(checked_legacy, self.receipt)
        bad_paths = [
            self.runner_temp / "alternate.json",
            self.runner_temp / "hexalith-ci-owners" / "hexalith-ci-owner.json",
            self.runner_temp / "hexalith-ci-owners" / "UpperCase" / "hexalith-ci-owner.json",
            self.runner_temp / "hexalith-ci-owners" / "1bad" / "hexalith-ci-owner.json",
            self.runner_temp / "hexalith-ci-owners" / ("a" * 64) / "hexalith-ci-owner.json",
            self.runner_temp / "hexalith-ci-owners" / "valid-slot" / "other.json",
            self.runner_temp / "hexalith-ci-owners" / "a" / "b" / "hexalith-ci-owner.json",
            self.runner_temp / "hexalith-ci-owners" / ".." / "hexalith-ci-owner.json",
        ]
        for candidate in bad_paths:
            with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                helper.checked_paths(self.root, candidate, self.evidence)
        outside = self.root / "outside-slots"
        outside.mkdir()
        (self.runner_temp / "hexalith-ci-owners").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            helper.checked_paths(self.root, valid_slot, self.evidence)

    def test_shared_runner_forwards_attach_profile_verifies_and_retains_per_profile_reports(self):
        private = self.runner_temp / "hexalith-native-build-multi" / "prepared"
        private.mkdir(parents=True)
        receipt_path = private / "receipt.json"
        receipt_path.write_text("prepared-receipt")
        digest = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
        (self.root / "module.json").write_text(json.dumps({"modules": [{"tests": [
            {"name": "lifecycle-package", "mode": "package"},
            {"name": "attached-lifecycle-package", "mode": "package"},
        ]}]}))
        base_env = {"CI_PREPARED_NATIVE_BUILD": str(receipt_path), "CI_PREPARED_NATIVE_BUILD_SHA256": digest}

        def trx_bytes(outcomes):
            rows = "".join(f'<UnitTestResult testId="t-{idx}" outcome="{outcome}" />'
                           for idx, outcome in enumerate(outcomes))
            passed = sum(1 for outcome in outcomes if outcome == "Passed")
            failed = sum(1 for outcome in outcomes if outcome == "Failed")
            not_executed = sum(1 for outcome in outcomes if outcome == "NotExecuted")
            return (f'<TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010">'
                    f'<Results>{rows}</Results><ResultSummary outcome="{"Completed" if failed == 0 else "Failed"}">'
                    f'<Counters total="{len(outcomes)}" executed="{len(outcomes) - not_executed}" '
                    f'passed="{passed}" failed="{failed}" notExecuted="{not_executed}" />'
                    f'</ResultSummary></TestRun>').encode()

        for case in ("exact", "attached-below-floor", "attached-skipped", "attached-tampered-trx",
                     "attached-missing-result", "attached-wrong-profile", "attached-foreign-owner",
                     "attached-failed-retains-both"):
            with self.subTest(case=case):
                self.reset_job_records()
                shutil.rmtree(self.runner_temp / "hexalith-ci-owners", ignore_errors=True)
                shutil.rmtree(self.root / "TestResults", ignore_errors=True)
                slot_receipt = helper.owner_slot_receipt(self.runner_temp, "lifecycle-package")
                owner_evidence = self.root / "TestResults" / "shared-ci" / "runner-owned" / "lifecycle-package"
                attached_evidence = self.root / "TestResults" / "shared-ci" / "runner-owned" / "attached-lifecycle-package"
                owner_dir, owner_result, _ = self.published_diagnostics()
                owner_file = owner_dir / "owner.json"
                owner_file.write_text(json.dumps({**self.owner, "selectedTest": {
                    "name": "lifecycle-package", "mode": "package", "executor": "mtp",
                }}))
                owner_file.chmod(0o600)
                owner_trx = trx_bytes(["Passed", "Passed", "Passed"])
                owner_sha = hashlib.sha256(owner_trx).hexdigest()
                owner_trx_file = owner_dir / f"native-{owner_sha}.trx"
                owner_trx_file.write_bytes(owner_trx)
                owner_trx_file.chmod(0o600)
                owner_result["terminal"].update(outcome="passed", cause="tests-completed")
                owner_result["diagnostics"] = [ref for ref in owner_result["diagnostics"] if ref["id"] != "native-report"]
                owner_result["diagnostics"].append({"id": "native-report", "classification": "internal", "redacted": True,
                                                    "reference": owner_trx_file.name, "contentIdentity": "sha256:" + owner_sha})
                self.publish_result(owner_dir, owner_result)

                attached_run_id = "d" * 32
                attached_attempt_id = "e" * 32
                attached_dir = self.state / "diagnostics" / attached_run_id
                shutil.rmtree(attached_dir, ignore_errors=True)
                attached_dir.mkdir(parents=True)
                attached_outcomes = (
                    ["Passed"] if case == "attached-below-floor"
                    else ["Passed", "NotExecuted"] if case == "attached-skipped"
                    else ["Passed", "Failed"] if case == "attached-failed-retains-both"
                    else ["Passed", "Passed"]
                )
                attached_trx = trx_bytes(attached_outcomes)
                attached_sha = hashlib.sha256(attached_trx).hexdigest()
                attached_trx_file = attached_dir / f"native-{attached_sha}.trx"
                attached_trx_file.write_bytes(attached_trx if case != "attached-tampered-trx" else attached_trx + b"\n")
                attached_trx_file.chmod(0o600)
                attached_lifecycle = json.dumps({"runId": attached_run_id, "outcome": "passed"}).encode()
                attached_lifecycle_sha = hashlib.sha256(attached_lifecycle).hexdigest()
                attached_lifecycle_file = attached_dir / f"lifecycle-{attached_lifecycle_sha}.json"
                attached_lifecycle_file.write_bytes(attached_lifecycle)
                attached_lifecycle_file.chmod(0o600)
                attached_result = {
                    "schema": "hexalith.test-result.v1",
                    "policyId": "hexalith.platform.candidate-and-attachment-policy.v1",
                    "bindings": {
                        "run": {
                            "runId": attached_run_id,
                            "ownerRunId": "f" * 32 if case == "attached-foreign-owner" else self.owner["runId"],
                            "attemptId": attached_attempt_id,
                            "environmentId": self.owner["environmentId"],
                            "role": "attached",
                        },
                        "environment": {
                            "mode": "package",
                            "executionContext": self.owner["executionContext"],
                        },
                    },
                    "terminal": {
                        "outcome": "failed" if case == "attached-failed-retains-both" else "passed",
                        "cause": "test-failure" if case == "attached-failed-retains-both" else "tests-completed",
                    },
                    "diagnostics": [
                        {"id": "lifecycle", "classification": "internal", "redacted": True,
                         "reference": attached_lifecycle_file.name, "contentIdentity": "sha256:" + attached_lifecycle_sha},
                        {"id": "native-report", "classification": "internal", "redacted": True,
                         "reference": attached_trx_file.name, "contentIdentity": "sha256:" + attached_sha},
                    ],
                }
                if case != "attached-missing-result":
                    self.publish_result(attached_dir, attached_result)

                attachment_record = {
                    "originalAttachmentRequestId": "9" * 32,
                    "environmentId": self.owner["environmentId"],
                    "ownerRunId": self.owner["runId"],
                    "attachedRunId": attached_run_id,
                    "outcome": "failed" if case == "attached-failed-retains-both" else "passed",
                    "endReason": "terminal-outcome",
                    "termination": {"leftoverWorkIds": [], "failures": []},
                    "execution": {
                        "profile": "other-package" if case == "attached-wrong-profile" else "attached-lifecycle-package",
                        "mode": "package",
                        "attemptId": attached_attempt_id,
                    },
                }
                attachments_file = owner_dir / "attachments.json"
                attachments_file.write_text(json.dumps({
                    "schema": helper.ATTACHMENTS_SCHEMA,
                    "ownerRunId": self.owner["runId"],
                    "attachments": [attachment_record],
                }))
                attachments_file.chmod(0o600)

                relayed_attached = [{
                    "profile": "attached-lifecycle-package",
                    "status": "failed" if case == "attached-failed-retains-both" else "completed",
                    "outcome": {"exitCode": "ProductOrTest" if case == "attached-failed-retains-both" else "Success"},
                    "diagnostics": [],
                    "runId": attached_run_id,
                    "attachment": attachment_record,
                    "testResultPath": str(attached_dir / "test-result.json"),
                }]
                extra_env = {
                    **base_env,
                    "FAKE_ATTACHED_RESULTS": json.dumps(relayed_attached),
                    "FAKE_EXIT_CODE": "1" if case == "attached-failed-retains-both" else "0",
                }
                with (patch.dict(os.environ, extra_env), self.fake_tool("shared-success"),
                      patch.object(helper, "verify_tool"), patch.object(helper, "verify_preparation")):
                    code = helper.run_integration(
                        self.root, "module.json", ["lifecycle-package"], slot_receipt, owner_evidence,
                        timeout=60, prepared_native_build=True, minimum_tests=3,
                        attached_profiles=["attached-lifecycle-package"],
                        attached_minimum_tests={"attached-lifecycle-package": 2},
                        attached_evidence={"attached-lifecycle-package": attached_evidence},
                    )
                self.assertEqual(code, 0 if case == "exact" else 1)
                arguments = json.loads((self.root / "actual-tool-args.json").read_text())
                self.assertIn("--attach-profile=attached-lifecycle-package", arguments)
                self.assertIn("--ci-owner-receipt=" + str(slot_receipt), arguments)
                self.assertEqual([self.owner["runId"]], [record["runId"] for record in self.downs()])
                if case in ("exact", "attached-failed-retains-both"):
                    self.assertTrue((owner_evidence / "test-result.json").is_file())
                    self.assertTrue((owner_evidence / owner_trx_file.name).is_file())
                    self.assertTrue((attached_evidence / "test-result.json").is_file())
                    self.assertTrue((attached_evidence / attached_trx_file.name).is_file())

    def test_finalize_all_cleans_every_slot_even_when_an_earlier_slot_fails(self):
        evidence_root = self.root / "TestResults" / "shared-ci" / "runner-owned"
        first_slot = helper.owner_slot_receipt(self.runner_temp, "alpha-package")
        second_slot = helper.owner_slot_receipt(self.runner_temp, "beta-package")
        for slot, run_id in ((first_slot, "1" * 32), (second_slot, "2" * 32)):
            slot.parent.mkdir(parents=True, exist_ok=True)
            slot.write_text(json.dumps({**self.owner, "runId": run_id}))
            slot.chmod(0o600)
        attempted = []

        def fake_finalize(root, receipt, evidence, timeout=helper.DOWN_TIMEOUT_SECONDS, job_status=""):
            attempted.append((receipt.parent.name, evidence.name, job_status))
            return 1 if receipt == first_slot else 0

        with patch.object(helper, "finalize", side_effect=fake_finalize):
            self.assertEqual(helper.finalize_all(self.root, evidence_root, job_status="cancelled"), 1)
        self.assertEqual(attempted, [("alpha-package", "alpha-package", "cancelled"),
                                     ("beta-package", "beta-package", "cancelled")])
        # All slots succeed -> returns 0.
        attempted.clear()
        with patch.object(helper, "finalize", return_value=0) as finalize_mock:
            self.assertEqual(helper.finalize_all(self.root, evidence_root, job_status="success"), 0)
        self.assertEqual(finalize_mock.call_count, 2)
        # Symlinked slot root fails closed.
        shutil.rmtree(self.runner_temp / "hexalith-ci-owners")
        outside = self.root / "outside-owners"
        outside.mkdir()
        (self.runner_temp / "hexalith-ci-owners").symlink_to(outside, target_is_directory=True)
        self.assertEqual(helper.finalize_all(self.root, evidence_root, job_status="failure"), 1)

    def test_multi_slot_cancellation_defers_cleanup_and_finalize_all_drains_and_retains_both_slots(self):
        private = self.runner_temp / "hexalith-native-build-cancel" / "prepared"
        private.mkdir(parents=True)
        prepared_receipt = private / "receipt.json"
        prepared_receipt.write_text("prepared-receipt")
        prepared_digest = hashlib.sha256(prepared_receipt.read_bytes()).hexdigest()
        (self.root / "module.json").write_text(json.dumps({"modules": [{"tests": [
            {"name": "platform-package", "mode": "package"},
            {"name": "lifecycle-package", "mode": "package"},
            {"name": "attached-lifecycle-package", "mode": "package"},
        ]}]}))
        prepared_env = {"CI_PREPARED_NATIVE_BUILD": str(prepared_receipt), "CI_PREPARED_NATIVE_BUILD_SHA256": prepared_digest}
        evidence_root = self.root / "TestResults" / "shared-ci" / "runner-owned"

        def write_owner_diagnostics(owner_record, profile_name, trx_count, *, terminal_outcome="passed", terminal_cause="tests-completed"):
            directory = self.state / "diagnostics" / owner_record["runId"]
            directory.mkdir(parents=True, exist_ok=True)
            owner_file = directory / "owner.json"
            owner_file.write_text(json.dumps({**owner_record, "selectedTest": {
                "name": profile_name, "mode": "package", "executor": "mtp",
            }}))
            owner_file.chmod(0o600)
            rows = "".join(f'<UnitTestResult testId="t-{idx}" outcome="Passed" />' for idx in range(trx_count))
            trx = (f'<TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010">'
                   f'<Results>{rows}</Results><ResultSummary outcome="Completed">'
                   f'<Counters total="{trx_count}" executed="{trx_count}" passed="{trx_count}" failed="0" />'
                   f'</ResultSummary></TestRun>').encode()
            trx_sha = hashlib.sha256(trx).hexdigest()
            trx_file = directory / f"native-{trx_sha}.trx"
            trx_file.write_bytes(trx)
            trx_file.chmod(0o600)
            lifecycle = json.dumps({"runId": owner_record["runId"], "outcome": terminal_outcome}).encode()
            lc_sha = hashlib.sha256(lifecycle).hexdigest()
            lc_file = directory / f"lifecycle-{lc_sha}.json"
            lc_file.write_bytes(lifecycle)
            lc_file.chmod(0o600)
            result_doc = {
                "schema": "hexalith.test-result.v1",
                "policyId": "hexalith.platform.candidate-and-attachment-policy.v1",
                "bindings": {
                    "run": {
                        "runId": owner_record["runId"],
                        "ownerRunId": owner_record["runId"],
                        "attemptId": owner_record["attemptId"],
                        "environmentId": owner_record["environmentId"],
                        "role": "owner",
                    },
                    "environment": {
                        "mode": "package",
                        "executionContext": owner_record["executionContext"],
                    },
                },
                "terminal": {"outcome": terminal_outcome, "cause": terminal_cause},
                "diagnostics": [
                    {"id": "lifecycle", "classification": "internal", "redacted": True,
                     "reference": lc_file.name, "contentIdentity": "sha256:" + lc_sha},
                    {"id": "native-report", "classification": "internal", "redacted": True,
                     "reference": trx_file.name, "contentIdentity": "sha256:" + trx_sha},
                ],
            }
            self.publish_result(directory, result_doc)
            return directory, trx_file.name

        # Slot 1: platform-package completes cleanly.
        owner1 = {**self.owner, "runId": "1" * 32, "attemptId": "2" * 32, "environmentId": "3" * 32}
        _, slot1_trx = write_owner_diagnostics(owner1, "platform-package", 2)
        slot1_receipt = helper.owner_slot_receipt(self.runner_temp, "platform-package")
        slot1_evidence = evidence_root / "platform-package"
        with (patch.dict(os.environ, prepared_env), self.fake_tool("shared-success", FAKE_CI_OWNER=json.dumps(owner1)),
              patch.object(helper, "verify_tool"), patch.object(helper, "verify_preparation")):
            self.assertEqual(
                helper.run_integration(self.root, "module.json", ["platform-package"], slot1_receipt, slot1_evidence,
                                       timeout=60, prepared_native_build=True, minimum_tests=2),
                0,
            )
        self.assertEqual([owner1["runId"]], [record["runId"] for record in self.downs()])

        # Slot 2: lifecycle-package with attached-lifecycle-package is interrupted mid-run by SIGINT.
        owner2 = {**self.owner, "runId": "4" * 32, "attemptId": "5" * 32, "environmentId": "6" * 32}
        owner2_dir, slot2_trx = write_owner_diagnostics(owner2, "lifecycle-package", 2, terminal_outcome="cancelled", terminal_cause="run-cancelled")
        attached_run_id = "7" * 32
        attached_attempt_id = "8" * 32
        attached_dir = self.state / "diagnostics" / attached_run_id
        attached_dir.mkdir(parents=True, exist_ok=True)
        attached_trx = (b'<TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010">'
                        b'<Results><UnitTestResult testId="a-0" outcome="Passed" /></Results>'
                        b'<ResultSummary outcome="Completed"><Counters total="1" executed="1" passed="1" failed="0" />'
                        b'</ResultSummary></TestRun>')
        attached_trx_sha = hashlib.sha256(attached_trx).hexdigest()
        attached_trx_file = attached_dir / f"native-{attached_trx_sha}.trx"
        attached_trx_file.write_bytes(attached_trx)
        attached_trx_file.chmod(0o600)
        attached_result_doc = {
            "schema": "hexalith.test-result.v1",
            "policyId": "hexalith.platform.candidate-and-attachment-policy.v1",
            "bindings": {
                "run": {
                    "runId": attached_run_id,
                    "ownerRunId": owner2["runId"],
                    "attemptId": attached_attempt_id,
                    "environmentId": owner2["environmentId"],
                    "role": "attached",
                },
                "environment": {
                    "mode": "package",
                    "executionContext": owner2["executionContext"],
                },
            },
            "terminal": {"outcome": "withdrawn", "cause": "ci-job-cancelled"},
            "diagnostics": [
                {"id": "native-report", "classification": "internal", "redacted": True,
                 "reference": attached_trx_file.name, "contentIdentity": "sha256:" + attached_trx_sha},
            ],
        }
        self.publish_result(attached_dir, attached_result_doc)
        attachments_file = owner2_dir / "attachments.json"
        attachments_file.write_text(json.dumps({
            "schema": helper.ATTACHMENTS_SCHEMA,
            "ownerRunId": owner2["runId"],
            "attachments": [{
                "originalAttachmentRequestId": "9" * 32,
                "environmentId": owner2["environmentId"],
                "ownerRunId": owner2["runId"],
                "attachedRunId": attached_run_id,
                "outcome": "withdrawn",
                "execution": {
                    "profile": "attached-lifecycle-package",
                    "mode": "package",
                    "attemptId": attached_attempt_id,
                },
            }],
        }))
        attachments_file.chmod(0o600)

        slot2_receipt = helper.owner_slot_receipt(self.runner_temp, "lifecycle-package")
        slot2_evidence = evidence_root / "lifecycle-package"
        attached_evidence = evidence_root / "attached-lifecycle-package"
        (self.root / "actual-tool-ready").unlink(missing_ok=True)

        def send_sigint():
            self.wait_for(self.root / "actual-tool-ready")
            os.kill(os.getpid(), signal.SIGINT)

        canceller = threading.Thread(target=send_sigint, daemon=True)
        started = time.monotonic()
        with (patch.dict(os.environ, prepared_env), self.fake_tool("wait", FAKE_CI_OWNER=json.dumps(owner2)),
              patch.object(helper, "verify_tool"), patch.object(helper, "verify_preparation")):
            canceller.start()
            code = helper.run_integration(
                self.root, "module.json", ["lifecycle-package"], slot2_receipt, slot2_evidence,
                timeout=60, prepared_native_build=True, minimum_tests=2,
                attached_profiles=["attached-lifecycle-package"],
                attached_minimum_tests={"attached-lifecycle-package": 1},
                attached_evidence={"attached-lifecycle-package": attached_evidence},
            )
            canceller.join(timeout=10)
        self.assertEqual(code, 130)
        self.assertLess(time.monotonic() - started, helper.CANCELLATION_FINAL_SECONDS)
        # Slot 2 cleanup is deferred to the always() finalizer, so only slot 1 has run down so far.
        self.assertEqual([owner1["runId"]], [record["runId"] for record in self.downs()])

        # Run the REAL unmocked finalize_all across both slots.
        with (self.fake_tool("shared-success", FAKE_DOWN_ECHO_RUN_ID="1"),
              patch.object(helper, "verify_tool")):
            self.assertEqual(helper.finalize_all(self.root, evidence_root, job_status="cancelled"), 0)

        finalizer_downs = [record for record in self.downs() if record["jobStatus"] == "cancelled"]
        self.assertEqual({owner1["runId"], owner2["runId"]}, {record["runId"] for record in finalizer_downs})
        for slot_dir in (slot1_evidence, slot2_evidence):
            cleanups = sorted(slot_dir.glob("cleanup-*.json"))
            self.assertTrue(cleanups, f"Missing cleanup records in {slot_dir}")
            latest = json.loads(cleanups[-1].read_text())
            self.assertTrue(latest["verified"])
            self.assertEqual(latest["jobStatus"], "cancelled")
        self.assertTrue((slot1_evidence / "test-result.json").is_file())
        self.assertTrue((slot1_evidence / slot1_trx).is_file())
        self.assertTrue((slot2_evidence / "test-result.json").is_file())
        self.assertTrue((slot2_evidence / "attachments.json").is_file())
        self.assertTrue((slot2_evidence / slot2_trx).is_file())
        self.assertTrue((attached_evidence / "test-result.json").is_file())
        self.assertTrue((attached_evidence / attached_trx_file.name).is_file())

    def test_finalize_all_legacy_unmocked_isolation_priority_shared_deadline_and_idle_validation(self):
        evidence_root = self.root / "TestResults" / "shared-ci" / "runner-owned"
        # Idle invalid job_status must still raise ValueError.
        with self.assertRaisesRegex(ValueError, "unsupported CI finalizer job status"):
            helper.finalize_all(self.root, evidence_root, job_status="bogus")

        # Unmocked finalize_all on legacy $RUNNER_TEMP/hexalith-ci-owner.json.
        legacy = self.runner_temp / helper.OWNER_RECEIPT
        legacy.write_text(json.dumps(self.owner))
        legacy.chmod(0o600)
        with (self.fake_tool("shared-success", FAKE_DOWN_ECHO_RUN_ID="1"),
              patch.object(helper, "verify_tool")):
            self.assertEqual(helper.finalize_all(self.root, evidence_root, job_status="cancelled"), 0)
        self.assertEqual([self.owner["runId"]], [record["runId"] for record in self.downs()])
        cleanups = sorted(evidence_root.glob("cleanup-*.json"))
        self.assertTrue(cleanups)
        self.assertTrue(json.loads(cleanups[-1].read_text())["verified"])

        # Exception isolation across legacy + slots, and unfinalized-first priority with shared monotonic deadline.
        alpha_slot = helper.owner_slot_receipt(self.runner_temp, "alpha-package")
        beta_slot = helper.owner_slot_receipt(self.runner_temp, "beta-package")
        for slot, run_id in ((alpha_slot, "a" * 32), (beta_slot, "b" * 32)):
            slot.parent.mkdir(parents=True, exist_ok=True)
            slot.write_text(json.dumps({**self.owner, "runId": run_id}))
            slot.chmod(0o600)
        # Mark alpha-package as already cleaned; legacy already has verified cleanup above; beta-package is unfinalized.
        alpha_evidence = evidence_root / "alpha-package"
        helper.write_cleanup_record(alpha_evidence, {
            "schema": helper.CLEANUP_SCHEMA,
            "status": "completed",
            "executionContext": helper.ci_context(),
            "jobStatus": "",
            "verified": True,
        })

        order = []
        observed_timeouts = []
        clock = [100.0]

        def fake_monotonic():
            return clock[0]

        def fake_finalize(root, receipt, evidence, timeout=helper.DOWN_TIMEOUT_SECONDS, job_status=""):
            label = "legacy" if receipt == legacy else receipt.parent.name
            order.append(label)
            observed_timeouts.append(timeout)
            clock[0] += 4.0
            if label == "beta-package":
                raise OSError("boom")
            return 0

        with (patch.object(helper.time, "monotonic", side_effect=fake_monotonic),
              patch.object(helper, "finalize", side_effect=fake_finalize)):
            # Timeout of 10s: beta-package runs first (unfinalized, gets 10s, raises OSError, advances clock +4s),
            # then legacy (gets 6s, advances +4s), then alpha-package (gets 2s, advances +4s).
            self.assertEqual(helper.finalize_all(self.root, evidence_root, timeout=10, job_status="cancelled"), 1)
        self.assertEqual(order, ["beta-package", "legacy", "alpha-package"])
        self.assertEqual(observed_timeouts, [10, 6, 2])

        # When the shared monotonic deadline is exhausted by an earlier slot, remaining slots fail closed without running.
        order.clear()
        clock[0] = 200.0

        def slow_finalize(root, receipt, evidence, timeout=helper.DOWN_TIMEOUT_SECONDS, job_status=""):
            label = "legacy" if receipt == legacy else receipt.parent.name
            order.append(label)
            clock[0] += 12.0
            return 0

        with (patch.object(helper.time, "monotonic", side_effect=fake_monotonic),
              patch.object(helper, "finalize", side_effect=slow_finalize)):
            self.assertEqual(helper.finalize_all(self.root, evidence_root, timeout=10, job_status="cancelled"), 1)
        self.assertEqual(order, ["beta-package"])

    def test_finalize_protects_attached_run_id_process_until_exact_down(self):
        attached_run_id = "e" * 32
        owner_dir = self.state / "diagnostics" / self.owner["runId"]
        owner_dir.mkdir(parents=True, exist_ok=True)
        attachments_file = owner_dir / "attachments.json"
        attachments_file.write_text(json.dumps({
            "schema": helper.ATTACHMENTS_SCHEMA,
            "ownerRunId": self.owner["runId"],
            "attachments": [{
                "originalAttachmentRequestId": "9" * 32,
                "environmentId": self.owner["environmentId"],
                "ownerRunId": self.owner["runId"],
                "attachedRunId": attached_run_id,
                "outcome": None,
            }],
        }))
        attachments_file.chmod(0o600)
        receipt = self.runner_temp / helper.OWNER_RECEIPT
        receipt.write_text(json.dumps(self.owner))
        receipt.chmod(0o600)

        # Spawn a real session leader (gate) -> tool (direct child) -> attached child (grandchild tagged with attachedRunId).
        pid_file = self.root / "attached-child.pid"
        tool_script = (
            "import os, pathlib, subprocess, sys, time\n"
            "env = {**os.environ, 'HEXALITH_G4_RUN_ID': sys.argv[1]}\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], env=env)\n"
            "pathlib.Path(sys.argv[2]).write_text(str(child.pid))\n"
            "time.sleep(60)\n"
        )
        launcher = subprocess.Popen(
            [sys.executable, "-c", (
                "import subprocess, sys, time\n"
                "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2], sys.argv[3]])\n"
                "time.sleep(60)\n"
            ), tool_script, attached_run_id, str(pid_file)],
            start_new_session=True,
        )
        try:
            self.wait_for(pid_file)
            attached_pid = int(pid_file.read_text().strip())
            record = helper.write_process_record(receipt, helper.ci_context(), launcher.pid)
            self.assertIn(attached_run_id, helper.verified_attached_run_ids(self.owner))
            # Verify unowned_survivors leaves the attached child protected when attachedRunId is included.
            protected = {self.owner["runId"], *helper.verified_attached_run_ids(self.owner)}
            self.assertNotIn(attached_pid, helper.unowned_survivors(record, protected))

            observed_alive_at_down = []

            def check_alive_in_down(*args, **kwargs):
                observed_alive_at_down.append(helper.process_identity(attached_pid) is not None)
                return 0

            with (patch.object(helper, "verify_tool"),
                  patch.object(helper, "exact_down", side_effect=check_alive_in_down)):
                self.assertEqual(helper.finalize(self.root, receipt, self.evidence, job_status="cancelled"), 0)
            self.assertEqual(observed_alive_at_down, [True])
        finally:
            try:
                if pid_file.exists():
                    os.kill(int(pid_file.read_text().strip()), signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                launcher.kill()
                launcher.wait(timeout=5)
            except OSError:
                pass

    def test_run_integration_prelaunch_guards_and_strict_attached_verification_and_retention(self):
        (self.root / "module.json").write_text(json.dumps({"modules": [{"tests": [
            {"name": "lifecycle-package", "mode": "package"},
            {"name": "attached-one", "mode": "package"},
            {"name": "attached-two", "mode": "package"},
        ]}]}))
        slot_receipt = helper.owner_slot_receipt(self.runner_temp, "lifecycle-package")
        evidence_root = self.root / "TestResults" / "shared-ci" / "runner-owned"
        owner_evidence = evidence_root / "lifecycle-package"
        att_one_evidence = evidence_root / "attached-one"

        # 1. Pre-launch ValueError guards in run_integration.
        with self.assertRaisesRegex(ValueError, "at least one owner profile"):
            helper.run_integration(self.root, "module.json", [], slot_receipt, owner_evidence,
                                   attached_profiles=["attached-one"])
        with self.assertRaisesRegex(ValueError, "qualification owners"):
            helper.run_integration(self.root, "module.json", ["lifecycle-package"], slot_receipt, owner_evidence,
                                   owners=["eventstore"], attached_profiles=["attached-one"])
        with self.assertRaisesRegex(ValueError, "require prepared_native_build"):
            helper.run_integration(self.root, "module.json", ["lifecycle-package"], slot_receipt, owner_evidence,
                                   prepared_native_build=False, attached_profiles=["attached-one"],
                                   attached_minimum_tests={"attached-one": 1})
        for bad_mins in ({"unknown": 1}, {"attached-one": 0}, {"attached-one": True}):
            with self.subTest(bad_mins=bad_mins):
                with self.assertRaises(ValueError):
                    helper.run_integration(self.root, "module.json", ["lifecycle-package"], slot_receipt, owner_evidence,
                                           prepared_native_build=True, attached_profiles=["attached-one"],
                                           attached_minimum_tests=bad_mins)
        # Colliding attached_evidence with owner evidence or sibling attached evidence.
        with self.assertRaisesRegex(ValueError, "distinct from owner and sibling evidence"):
            helper.run_integration(self.root, "module.json", ["lifecycle-package"], slot_receipt, owner_evidence,
                                   attached_profiles=["attached-one"],
                                   attached_evidence={"attached-one": owner_evidence})
        with self.assertRaisesRegex(ValueError, "distinct from owner and sibling evidence"):
            helper.run_integration(self.root, "module.json", ["lifecycle-package"], slot_receipt, owner_evidence,
                                   attached_profiles=["attached-one", "attached-two"],
                                   attached_evidence={"attached-one": att_one_evidence, "attached-two": att_one_evidence})
        with self.assertRaisesRegex(ValueError, "TestResults"):
            helper.run_integration(self.root, "module.json", ["lifecycle-package"], slot_receipt, owner_evidence,
                                   attached_profiles=["attached-one"],
                                   attached_evidence={"attached-one": self.root / "outside"})

        # 2. validate_diagnostic_attached rejects missing/owner-matching attemptId even when attempt_id=None.
        attached_run_id = "c" * 32
        base_attached_doc = {
            "schema": "hexalith.test-result.v1",
            "policyId": "hexalith.platform.candidate-and-attachment-policy.v1",
            "bindings": {
                "run": {
                    "runId": attached_run_id,
                    "ownerRunId": self.owner["runId"],
                    "attemptId": self.owner["attemptId"],
                    "environmentId": self.owner["environmentId"],
                    "role": "attached",
                },
                "environment": {"mode": "package", "executionContext": self.owner["executionContext"]},
            },
            "terminal": {"outcome": "passed", "cause": "tests-completed"},
            "diagnostics": [],
        }
        with self.assertRaisesRegex(ValueError, "foreign result"):
            helper.validate_diagnostic_attached(base_attached_doc, self.owner, attached_run_id, None)
        bad_attempt_doc = json.loads(json.dumps(base_attached_doc))
        bad_attempt_doc["bindings"]["run"]["attemptId"] = "not-hex"
        with self.assertRaisesRegex(ValueError, "foreign result"):
            helper.validate_diagnostic_attached(bad_attempt_doc, self.owner, attached_run_id, None)

        # 3. retain_attached_artifacts: strict allowlist (no fallthrough), collision, duplicates, malformed entry, digest-before-write.
        attached_attempt_id = "d" * 32
        attached_dir = self.state / "diagnostics" / attached_run_id
        attached_dir.mkdir(parents=True, exist_ok=True)
        valid_attached_doc = json.loads(json.dumps(base_attached_doc))
        valid_attached_doc["bindings"]["run"]["attemptId"] = attached_attempt_id
        self.publish_result(attached_dir, valid_attached_doc)
        entry_one = {
            "ownerRunId": self.owner["runId"],
            "environmentId": self.owner["environmentId"],
            "attachedRunId": attached_run_id,
            "execution": {"profile": "attached-one", "mode": "package", "attemptId": attached_attempt_id},
        }
        doc = {"schema": helper.ATTACHMENTS_SCHEMA, "ownerRunId": self.owner["runId"], "attachments": [entry_one]}
        # No fallthrough from attached_evidence to slot_evidence_root.
        with self.assertRaisesRegex(ValueError, "allowlist"):
            helper.retain_attached_artifacts(self.owner, doc, owner_evidence,
                                             attached_evidence={}, slot_evidence_root=evidence_root)
        # Collision with owner evidence.
        with self.assertRaisesRegex(ValueError, "collides"):
            helper.retain_attached_artifacts(self.owner, doc, owner_evidence,
                                             attached_evidence={"attached-one": owner_evidence})
        # Collision with existing sibling owner slot directory.
        sibling_slot = helper.owner_slot_receipt(self.runner_temp, "attached-one")
        sibling_slot.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self.assertRaisesRegex(ValueError, "collides"):
                helper.retain_attached_artifacts(self.owner, doc, owner_evidence, slot_evidence_root=evidence_root)
        finally:
            shutil.rmtree(sibling_slot.parent)
        # Malformed non-dict entry refused.
        with self.assertRaisesRegex(ValueError, "malformed"):
            helper.retain_attached_artifacts(self.owner, {**doc, "attachments": ["bad"]}, owner_evidence,
                                             slot_evidence_root=evidence_root)
        # Duplicate profile refused.
        dup_entry = {**entry_one, "attachedRunId": "f" * 32}
        with self.assertRaisesRegex(ValueError, "duplicate attached profile"):
            helper.retain_attached_artifacts(self.owner, {**doc, "attachments": [entry_one, dup_entry]}, owner_evidence,
                                             slot_evidence_root=evidence_root)
        # Tampered declared diagnostic fails BEFORE writing test-result.json.
        bad_diag_sha = "0" * 64
        bad_lc = attached_dir / f"lifecycle-{bad_diag_sha}.json"
        bad_lc.write_bytes(b'{"runId": "mismatch"}')
        bad_lc.chmod(0o600)
        tampered_attached_doc = {
            **valid_attached_doc,
            "diagnostics": [{"id": "lifecycle", "classification": "internal", "redacted": True,
                             "reference": bad_lc.name, "contentIdentity": "sha256:" + bad_diag_sha}],
        }
        self.publish_result(attached_dir, tampered_attached_doc)
        fresh_dest = evidence_root / "attached-one-tampered"
        with self.assertRaisesRegex(ValueError, "content identity"):
            helper.retain_attached_artifacts(self.owner, doc, owner_evidence,
                                             attached_evidence={"attached-one": fresh_dest})
        self.assertFalse((fresh_dest / "test-result.json").exists())

        # 4. Strict verify_shared_owner_result checks.
        owner_dir = self.state / "diagnostics" / self.owner["runId"]
        owner_dir.mkdir(parents=True, exist_ok=True)
        owner_file = owner_dir / "owner.json"
        owner_file.write_text(json.dumps({**self.owner, "selectedTest": {"name": "lifecycle-package", "mode": "package", "executor": "mtp"}}))
        owner_file.chmod(0o600)
        trx = (b'<TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010">'
               b'<Results><UnitTestResult testId="t1" outcome="Passed" /></Results>'
               b'<ResultSummary outcome="Completed"><Counters total="1" executed="1" passed="1" failed="0" /></ResultSummary></TestRun>')
        trx_sha = hashlib.sha256(trx).hexdigest()
        for target_dir, run_id, att_id, role in (
            (owner_dir, self.owner["runId"], self.owner["attemptId"], "owner"),
            (attached_dir, attached_run_id, attached_attempt_id, "attached"),
        ):
            trx_file = target_dir / f"native-{trx_sha}.trx"
            trx_file.write_bytes(trx)
            trx_file.chmod(0o600)
            self.publish_result(target_dir, {
                "schema": "hexalith.test-result.v1",
                "policyId": "hexalith.platform.candidate-and-attachment-policy.v1",
                "bindings": {
                    "run": {"runId": run_id, "ownerRunId": self.owner["runId"], "attemptId": att_id,
                            "environmentId": self.owner["environmentId"], "role": role},
                    "environment": {"mode": "package", "executionContext": self.owner["executionContext"]},
                },
                "terminal": {"outcome": "passed", "cause": "tests-completed"},
                "diagnostics": [{"id": "native-report", "classification": "internal", "redacted": True,
                                 "reference": trx_file.name, "contentIdentity": "sha256:" + trx_sha}],
            })
        slot_receipt.parent.mkdir(parents=True, exist_ok=True)
        slot_receipt.write_text(json.dumps(self.owner))
        slot_receipt.chmod(0o600)

        def build_valid_case():
            durable = {
                "ownerRunId": self.owner["runId"],
                "environmentId": self.owner["environmentId"],
                "attachedRunId": attached_run_id,
                "outcome": "passed",
                "endReason": "terminal-outcome",
                "termination": {"leftoverWorkIds": [], "failures": []},
                "execution": {"profile": "attached-one", "mode": "package", "attemptId": attached_attempt_id},
            }
            relayed = {
                "runId": self.owner["runId"],
                "testResultPath": str(owner_dir / "test-result.json"),
                "attachedResults": [{
                    "profile": "attached-one",
                    "status": "completed",
                    "outcome": {"exitCode": "Success"},
                    "runId": attached_run_id,
                    "attachment": json.loads(json.dumps(durable)),
                    "testResultPath": str(attached_dir / "test-result.json"),
                }],
            }
            return durable, relayed

        mutations = (
            ("extra-attachment", lambda d, r: ([d, {**d, "attachedRunId": "f" * 32}], r)),
            ("bad-status", lambda d, r: ([d], {**r, "attachedResults": [{**r["attachedResults"][0], "status": "passed"}]})),
            ("bad-attachment-outcome", lambda d, r: ([d], {**r, "attachedResults": [{**r["attachedResults"][0], "attachment": {**d, "outcome": "failed"}}]})),
            ("bad-end-reason", lambda d, r: ([{**d, "endReason": "expired"}], r)),
            ("mismatched-relayed-attempt", lambda d, r: ([d], {**r, "attachedResults": [{**r["attachedResults"][0], "attachment": {**d, "execution": {**d["execution"], "attemptId": "9" * 32}}}]})),
            ("dirty-termination-failures", lambda d, r: ([{**d, "termination": {"leftoverWorkIds": [], "failures": ["work:1"]}}], r)),
            ("dirty-termination-leftovers", lambda d, r: ([{**d, "termination": {"leftoverWorkIds": ["proc:1"], "failures": []}}], r)),
        )
        # Control passes.
        durable_ok, relayed_ok = build_valid_case()
        att_file = owner_dir / "attachments.json"
        att_file.write_text(json.dumps({"schema": helper.ATTACHMENTS_SCHEMA, "ownerRunId": self.owner["runId"], "attachments": [durable_ok]}))
        att_file.chmod(0o600)
        helper.verify_shared_owner_result(relayed_ok, slot_receipt, helper.ci_context(), "lifecycle-package", 1,
                                          attached_profiles=["attached-one"], attached_minimum_tests={"attached-one": 1})
        for label, mutate in mutations:
            with self.subTest(mutation=label):
                durable, relayed = build_valid_case()
                att_list, mutated_relayed = mutate(durable, relayed)
                att_file.write_text(json.dumps({"schema": helper.ATTACHMENTS_SCHEMA, "ownerRunId": self.owner["runId"], "attachments": att_list}))
                att_file.chmod(0o600)
                with self.assertRaises(ValueError):
                    helper.verify_shared_owner_result(mutated_relayed, slot_receipt, helper.ci_context(), "lifecycle-package", 1,
                                                      attached_profiles=["attached-one"], attached_minimum_tests={"attached-one": 1})


    def test_attachments_schema_matches_tooling_supported_schema(self):
        self.assertEqual("hexalith.g4-run-attachments.v1", helper.ATTACHMENTS_SCHEMA)
        doc_source = (
            Path(__file__).resolve().parents[3]
            / "src/libraries/Hexalith.Builds.Tooling/Runtime/CompositionAttachmentDocument.cs"
        ).read_text(encoding="utf-8")
        self.assertIn(f'SupportedSchema = "{helper.ATTACHMENTS_SCHEMA}"', doc_source)


if __name__ == "__main__":
    unittest.main()
