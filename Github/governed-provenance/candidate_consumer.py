"""One protected candidate package run. Use the existing exact-owner lifecycle unchanged."""
import base64
import hashlib
import hmac
import json
import pwd
import signal
import os
import re
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "run-module-integration")]
import candidate_provision as provision
import candidate_workspace as workspace
from candidate_authority import enrollment, get_json, loads, require
import run_module_integration as lifecycle

from candidate_worker import DOCUMENTS, RESOURCES, authority_pipe

ACCOUNT = "hx-candidate"
JOB = Path("/home/hx-candidate/job")


def clean_environment():
    for key in list(os.environ):
        if (key.startswith(("ACTIONS_", "HEXALITH_CANDIDATE_")) or key in {
                "GH_TOKEN", "GITHUB_TOKEN", "GITHUB_ENV", "GITHUB_PATH", "GITHUB_OUTPUT",
                "GITHUB_STATE", "GITHUB_STEP_SUMMARY", "GITHUB_EVENT_PATH"}):
            del os.environ[key]


def isolated(source, entry):
    clean_environment()
    projects = entry["IsolatedProjects"]
    require(isinstance(projects, list) and projects and len(projects) == len(set(projects)))
    for name in projects:
        path = source / name
        require(re.fullmatch(r"(?:[a-zA-Z0-9._-]+/)+[a-zA-Z0-9._-]+\.csproj", name)
                and path.resolve() == path and path.is_relative_to(source) and path.is_file())
        subprocess.run(["dotnet", "test", "--project", str(path), "--configuration", "Release"],
                       cwd=source, check=True)


def prepare(source, runner, entry, temporary):
    token = os.environ["GH_TOKEN"]
    clean_environment()
    workspace.clean(source, os.environ["GITHUB_SHA"])
    version = entry["ToolVersion"]
    require(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version))
    tool = {"version": version, "commands": ["hexalith-module"], "rollForward": False}
    pin = loads((source / ".config/dotnet-tools.json").read_bytes())
    require(pin["isRoot"] is True and pin["tools"]["hexalith.builds.module.cli"] == tool)
    try:
        provision.stage(temporary / "candidate-trust", entry, os.environ["GITHUB_SHA"], token)
    except Exception:
        raise ValueError("tool-qualification-authentication-unavailable") from None
    try:
        provision.restore(temporary / "candidate-prerequisites", entry)
    except Exception:
        raise ValueError("candidate-prerequisites-unavailable") from None
    # The command and the finalizer resolve only from this trusted, single-tool directory.
    (runner / ".config").mkdir(parents=True, mode=0o700)
    (runner / ".config/dotnet-tools.json").write_text(json.dumps({
        "version": 1, "isRoot": True, "tools": {"hexalith.builds.module.cli": tool}}))
    subprocess.run(["dotnet", "tool", "restore", "--configfile", str(provision.BUILDS / "NuGet.ci.Config")],
                   cwd=runner, check=True)
    lifecycle.verify_tool(runner)


def configure(entry, phase, temporary):
    config = temporary / ("candidate-" + phase + ".json")
    with config.open("x", encoding="utf-8") as output:
        json.dump(entry, output)
    os.environ["HEXALITH_CANDIDATE_GATE_CONFIG"] = str(config)


def authenticate(key, envelope):
    """Authenticate original runner bytes before using any field, including the producer map."""
    require(len(key) == 32 and 0 < len(envelope) <= 1024 * 1024)
    signed = loads(envelope)
    body = base64.b64decode(signed["body"], validate=True)
    require(set(signed) == {"body", "mac"} and hmac.compare_digest(
        hmac.digest(key, body, hashlib.sha256), base64.b64decode(signed["mac"], validate=True)),
        "candidate-observation-authentication-unavailable")
    record = loads(body)
    require(record["purpose"] == "hexalith.candidate-observations.v1")
    bindings = record["bindings"]
    context = bindings["environment"]["executionContext"]
    require(context["repository"] == os.environ["GITHUB_REPOSITORY"]
            and context["workflowRunId"] == os.environ["GITHUB_RUN_ID"]
            and context["workflowAttempt"] == int(os.environ["GITHUB_RUN_ATTEMPT"])
            and context["jobId"] == os.environ["GITHUB_JOB"]
            and bindings["candidate"]["committedRevision"] == os.environ["GITHUB_SHA"]
            and record["terminal"]["outcome"] == "passed", "foreign-candidate-observation")
    return record["observations"]["producer"]


def preserve(temporary, key, output):
    # The controller account owns this private directory. The execution account cannot access it.
    envelope = base64.b64decode(output.strip(), validate=True)
    authenticate(key, envelope)
    store = temporary / "protected-candidate"
    store.mkdir(mode=0o700)
    for name, value in (("capability", key), ("original.json", envelope)):
        with (store / name).open("xb") as target:
            target.write(value)
        (store / name).chmod(0o400)


def validation_inputs(entry, temporary, evidence):
    store = temporary / "protected-candidate"
    path = store / "original.json"
    try:
        key = (store / "capability").read_bytes()
        original = authenticate(key, path.read_bytes())
    except (OSError, KeyError, TypeError) as error:
        raise ValueError("candidate-observation-authentication-unavailable") from error
    try:
        submitted = loads((evidence / "candidate-producer.json").read_bytes())
    except (OSError, ValueError) as error:
        raise ValueError("candidate-producer-proof-required") from error
    require(isinstance(submitted, dict), "candidate-producer-proof-required")
    for field in ("artifactContentIdentities", "archives", "entries", "images"):
        expected = original.get(field, {})
        observed = submitted.get(field, {})
        require(isinstance(observed, dict), "candidate-producer-proof-required")
        if field == "images" and expected:
            expected = {item["resourceId"]: item for item in expected["images"]}
            observed = {item.get("resourceId"): item for item in observed.get("images", [])}
        for name, value in expected.items():
            if observed.get(name) != value and re.fullmatch(r"[a-zA-Z0-9._-]{1,200}", name):
                raise ValueError(f"candidate-producer-proof-required ({name})")
    require(original == submitted, "candidate-producer-proof-required")
    config = dict(entry, ArtifactEvidenceIdentity=original["artifactEvidenceIdentity"],
                  ArtifactContentIdentities=original["artifactContentIdentities"])
    return config, {"VerificationKey": base64.b64encode(key).decode(), "CapturePath": str(path)}


def worker(phase, handoff):
    uid = pwd.getpwnam(ACCOUNT).pw_uid
    require(uid != 0 and uid != os.getuid())
    # No runner or workflow command files, runner groups, host Docker socket or sudo.
    variables = {name: os.environ[name] for name in (
        "GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_JOB", "GITHUB_SHA",
        "GITHUB_ACTIONS", "CI", "RUNNER_ENVIRONMENT", "RUNNER_OS")}
    variables.update(GITHUB_WORKSPACE=str(JOB), RUNNER_TEMP=str(JOB / "temp"), HOME=str(JOB.parent), USER=ACCOUNT,
                     PATH="/opt/hx-candidate/tools:/usr/local/bin:/usr/bin:/bin",
                     XDG_RUNTIME_DIR=f"/run/user/{uid}", DOCKER_HOST=f"unix:///run/user/{uid}/docker.sock",
                     HEXALITH_DAPR_HOME=str(JOB / "dapr"))
    clean_environment()
    command = ["/usr/bin/sudo", "-n", "-u", ACCOUNT, "--", "/usr/bin/env", "-i",
               *(f"{key}={value}" for key, value in variables.items()),
               "/usr/bin/python3", "-IB", "/opt/hx-candidate/Github/governed-provenance/candidate_worker.py", phase]
    with subprocess.Popen(command, cwd="/", stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as child:
        # sudo relays the step signal to the lifecycle supervisor, which interrupts the tool only.
        def forward(signum, frame):
            child.send_signal(signum)
        previous = {sig: signal.signal(sig, forward) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            stdout, _ = child.communicate(json.dumps(handoff).encode())
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        return child.returncode, stdout


def record(evidence, code, output, status):
    directory = lifecycle.evidence_directory(evidence)
    try:
        summary = loads(output) if output else {}
        verified = code == 0 and summary.get("verified") is True and summary.get("status") == status
        # Treat the worker response as untrusted even for failed or interrupted runs.
        attempts = []
        for attempt in summary.get("attempts", [])[:lifecycle.MAX_CLEANUP_RECORDS]:
            remaining = attempt["remaining"]
            counts = {key: remaining[key] for key in RESOURCES
                      if type(remaining.get(key)) is int and 0 <= remaining[key] <= 2**31 - 1}
            attempts.append({"verified": attempt.get("verified") is True, "remaining": counts})
        exit_code = summary.get("processExitCode")
        lifecycle.publish_json(directory, "cleanup.json", {"verified": verified, "jobStatus": status,
            "cancelled": summary.get("cancelled") is True, "timedOut": summary.get("timedOut") is True,
            "processExitCode": exit_code if type(exit_code) is int and -255 <= exit_code <= 255 else None,
            "attempts": attempts,
            "allocated": summary.get("allocated") is True, "retryRequired": not verified}, replace=True)
        require(verified, "cleanup-unverified")
        if status != "success":
            return
        require(summary["allocated"] is True)
        for name in DOCUMENTS:
            body = base64.b64decode(summary["documents"][name], validate=True)
            require(len(body) <= lifecycle.FIXED_METADATA_BYTES)
            loads(body)
            descriptor = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            lifecycle.write_complete_diagnostic(descriptor, body)
    finally:
        os.close(directory)


def execute(phase):
    os.umask(0o077)
    root = lifecycle.job_root("GITHUB_WORKSPACE")
    temporary = lifecycle.job_root("RUNNER_TEMP")
    source = root / "source"
    runner = root / "runner"
    evidence = root / "TestResults/candidate"
    request = temporary / "candidate-policy/request.json"
    if phase == "isolated":
        entry = loads((HERE / "candidate-enrollment.json").read_bytes())[os.environ["GITHUB_REPOSITORY"]]
        workspace.clean(source, os.environ["GITHUB_SHA"])
        # Isolated builds alone have a nested preparation checkout. Never grant this
        # exclusion to the pristine package invocation on the next machine.
        destination = source / workspace.OUTPUT
        destination.parent.mkdir(exist_ok=True)
        require(destination.parent.resolve() == destination.parent and not destination.exists())
        (root / "authority").rename(destination)
        workspace.register(source, os.environ["CANDIDATE_BUILDS_WORKFLOW_SHA"])
        isolated(source, entry)
        return 0
    if phase == "finalize":
        status = os.environ["CI_JOB_STATUS"]
        code, output = worker(phase, {"status": status})
        record(evidence, code, output, status)
        return code

    entry = enrollment(os.environ, get_json, "consumer")
    if phase == "prepare":
        prepare(source, runner, entry, temporary)
        return 0
    require(phase in ("run", "validate"))
    if phase == "validate":
        cleanup = loads((evidence / "cleanup.json").read_bytes())
        require(cleanup["verified"] is True and cleanup["allocated"] is True and cleanup["jobStatus"] == "success")
    try:
        provision.recheck(os.environ["GH_TOKEN"])
    except Exception:
        raise ValueError("tool-qualification-authentication-unavailable") from None
    if phase == "run":
        credentials = {k: os.environ[k] for k in (
            "GH_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_URL")}
        key = os.urandom(32)
        credentials["CaptureKey"] = base64.b64encode(key).decode()
        code, output = worker(phase, {"started": os.environ["JOB_STARTED_EPOCH"], "credentials": credentials,
                                 "request": base64.b64encode(request.read_bytes()).decode(), "config": entry})
        if code == 0:
            preserve(temporary, key, output)
        return code
    config, proof = validation_inputs(entry, temporary, evidence)
    configure(config, phase, temporary)
    credentials = {k: os.environ.pop(k) for k in (
        "GH_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_URL")}
    pipe = authority_pipe(dict(credentials, **proof))
    try:
        return subprocess.run(lifecycle.TOOL + ["validate-result", "--candidate-request=" + str(request),
                              "--environment=" + str(evidence / "test-environment.json"),
                              "--result=" + str(evidence / "test-result.json"), "--output=json"], cwd=runner, check=False).returncode
    finally:
        os.close(pipe)
        os.environ.pop("HEXALITH_CANDIDATE_AUTHORITY_PIPE", None)


def main(phase):
    try:
        return execute(phase)
    except Exception as error:
        if isinstance(error, ValueError) and re.fullmatch(
                r"candidate-producer-proof-required(?: \([a-zA-Z0-9._-]{1,200}\))?"
                r"|candidate-observation-authentication-unavailable|foreign-candidate-observation"
                r"|tool-qualification-authentication-unavailable|candidate-prerequisites-unavailable", str(error)):
            return "HXP301 " + str(error)
        return "HXP301 candidate-consumer-unavailable"


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
