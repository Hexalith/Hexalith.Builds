"""Private Linux execution account. The controller and validation tool never run here."""
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "run-module-integration")]
import run_module_integration as lifecycle
from candidate_authority import loads, require
from candidate_workspace import clean

MANIFEST = "module/hexalith.module-manifest.v2.json"
DOCUMENTS = ("test-environment.json", "test-result.json", "candidate-producer.json")


def authority_pipe(credentials):
    """Single read by the CLI before it launches children. No bearer value in argv, files or env."""
    read, write = os.pipe()
    data = json.dumps(credentials).encode()
    require(len(data) <= 65536)

    def send():
        with os.fdopen(write, "wb") as stream:
            stream.write(data)

    threading.Thread(target=send, daemon=True).start()
    os.environ["HEXALITH_CANDIDATE_AUTHORITY_PIPE"] = f"/proc/{os.getpid()}/fd/{read}"
    return read


def retain(receipt, names=DOCUMENTS):
    owner = lifecycle.receipt_owner(receipt, lifecycle.ci_context())
    directory = Path(owner["stateDirectory"]) / "diagnostics" / owner["runId"]
    held = lifecycle.open_directory(Path(directory.anchor), directory, create=False)
    try:
        # Keep the byte order used for the producer digest. No user-chosen filenames.
        return {name: base64.b64encode(lifecycle.read_private_artifact(
            held, name, lifecycle.FIXED_METADATA_BYTES)).decode() for name in names}
    finally:
        os.close(held)


RESOURCES = ("containerIds", "processIds", "workspaceIds", "claimIds", "discoveryFailures")


def diagnostics(evidence):
    """Keep only the first execution status and counts from each exact-down attempt."""
    directory = lifecycle.evidence_directory(evidence)
    def read(name):
        try:
            return loads(lifecycle.read_private_artifact(directory, name, lifecycle.FIXED_METADATA_BYTES))
        except (OSError, ValueError):
            return {}
    try:
        execution = read("execution.json")
        attempts = []
        for number in range(1, lifecycle.MAX_CLEANUP_RECORDS + 1):
            attempt = read(lifecycle.CLEANUP_RECORD.format(number))
            if not attempt:
                break
            result = attempt.get("result") or {}
            remaining = result.get("remainingResources") or {}
            counts = {key: len(remaining[key]) for key in RESOURCES if isinstance(remaining.get(key), list)}
            attempts.append({"verified": attempt.get("verified") is True, "remaining": counts})
        return {"cancelled": execution.get("cancelled") is True, "timedOut": execution.get("timedOut") is True,
                "processExitCode": execution.get("processExitCode"), "attempts": attempts}
    finally:
        os.close(directory)


def execute(phase, handoff):
    os.umask(0o077)
    root = lifecycle.job_root("GITHUB_WORKSPACE")
    temporary = lifecycle.job_root("RUNNER_TEMP")
    runner = root / "runner"
    evidence = root / "TestResults/candidate"
    receipt = temporary / lifecycle.OWNER_RECEIPT
    if phase == "finalize":
        status = handoff["status"]
        code = lifecycle.finalize(runner, receipt, evidence, job_status=status)
        summary = {"verified": code == 0, "allocated": receipt.exists(), "status": status,
                   **diagnostics(evidence)}
        if code == 0 and receipt.exists() and status == "success":
            summary["documents"] = retain(receipt)
        print(json.dumps(summary))
        return code

    require(phase == "run" and not receipt.exists() and not evidence.exists())
    source = root / "source"
    clean(source, os.environ["GITHUB_SHA"])
    timeout = lifecycle.derived_timeout(40, 65, int(handoff["started"]))
    request = temporary / "request.json"
    with request.open("xb") as output:
        output.write(base64.b64decode(handoff["request"], validate=True))
    config = temporary / "gate.json"
    with config.open("x") as output:
        json.dump(handoff["config"], output)
    command = lifecycle.TOOL + ["test", "--manifest=" + str(source / MANIFEST), "--mode=package",
                                "--profile=platform-candidate", "--candidate-request=" + str(request),
                                "--ci-owner-receipt=" + str(receipt), "--output=json"]
    os.environ["HEXALITH_CANDIDATE_GATE_CONFIG"] = str(config)
    pipe = authority_pipe(handoff.pop("credentials"))
    try:
        code = lifecycle.execute_integration(command, runner, receipt, evidence, timeout)
        if code == 0 and "Suite" in handoff["config"]:
            # This is untrusted transport. Only the controller authenticates this envelope.
            print(retain(receipt, ("candidate-capture.json",))["candidate-capture.json"])
        return code
    finally:
        os.close(pipe)
        os.environ.pop("HEXALITH_CANDIDATE_AUTHORITY_PIPE", None)
        os.environ.pop("HEXALITH_CANDIDATE_GATE_CONFIG", None)


if __name__ == "__main__":
    try:
        require(os.getuid() != 0 and not os.access("/var/run/docker.sock", os.W_OK))
        sys.exit(execute(sys.argv[1], loads(sys.stdin.buffer.read())))
    except Exception:
        sys.exit("HXP301 worker-unavailable")
