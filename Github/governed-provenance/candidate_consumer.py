"""One protected candidate package run. Use the existing exact-owner lifecycle unchanged."""
import base64
import json
import pwd
import signal
import os
from pathlib import Path
import re
import subprocess
import sys

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "run-module-integration")]
import candidate_workspace as workspace
from candidate_authority import enrollment, get_json, loads, require
import run_module_integration as lifecycle

from candidate_worker import DOCUMENTS, RESOURCES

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


def prepare(source, runner, entry):
    clean_environment()
    workspace.clean(source, os.environ["GITHUB_SHA"])
    version = entry["ToolVersion"]
    require(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version))
    tool = {"version": version, "commands": ["hexalith-module"], "rollForward": False}
    pin = loads((source / ".config/dotnet-tools.json").read_bytes())
    require(pin["isRoot"] is True and pin["tools"]["hexalith.builds.module.cli"] == tool)
    # The command and the finalizer resolve only from this trusted, single-tool directory.
    (runner / ".config").mkdir(parents=True, mode=0o700)
    (runner / ".config/dotnet-tools.json").write_text(json.dumps({
        "version": 1, "isRoot": True, "tools": {"hexalith.builds.module.cli": tool}}))
    subprocess.run(["dotnet", "tool", "restore"], cwd=runner, check=True)
    lifecycle.verify_tool(runner)


def configure(entry, phase, temporary):
    config = temporary / ("candidate-" + phase + ".json")
    with config.open("x", encoding="utf-8") as output:
        json.dump(entry, output)
    os.environ["HEXALITH_CANDIDATE_GATE_CONFIG"] = str(config)
    os.environ["HEXALITH_CANDIDATE_GITHUB_TOKEN"] = os.environ.pop("GH_TOKEN")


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
        prepare(source, runner, entry)
        return 0
    require(phase in ("run", "validate"))
    if phase == "run":
        credentials = {k: os.environ[k] for k in (
            "GH_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_URL")}
        code, _ = worker(phase, {"started": os.environ["JOB_STARTED_EPOCH"], "credentials": credentials,
                                 "request": base64.b64encode(request.read_bytes()).decode(), "config": entry})
        return code
    cleanup = loads((evidence / "cleanup.json").read_bytes())
    require(cleanup["verified"] is True and cleanup["allocated"] is True and cleanup["jobStatus"] == "success")
    # Preserve producer observations for independent authentication. Never promote
    # a digest copied from runner output into the protected gate configuration.
    configure(entry, phase, temporary)
    return subprocess.run(lifecycle.TOOL + ["validate-result", "--candidate-request=" + str(request),
                          "--environment=" + str(evidence / "test-environment.json"),
                          "--result=" + str(evidence / "test-result.json")], cwd=runner, check=False).returncode


if __name__ == "__main__":
    try:
        sys.exit(execute(sys.argv[1]))
    except Exception:
        sys.exit("HXP301 candidate-consumer-unavailable")
