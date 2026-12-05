"""Run blocking declared package integration and recover exact same-job cleanup."""

from __future__ import annotations

import argparse
import ctypes
import errno
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess  # nosec B404 -- fixed module tool, checked paths and allowlisted single-token option values.
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET  # nosec B405 -- a bounded native report is authenticated and DTD/entity declarations are refused.

_spec = importlib.util.spec_from_file_location(
    "prepare_module_build", Path(__file__).parents[1] / "prepare-module-build" / "prepare_module_build.py"
)
_prepare = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_prepare)
read_json = _prepare.read_json
real_path = _prepare.real_path
SCHEMA = "hexalith.module.ci-owner-receipt.v1"
OWNER_RECEIPT = "hexalith-ci-owner.json"
OWNERS_DIRECTORY = "hexalith-ci-owners"
ATTACHMENTS_SCHEMA = "hexalith.composition.attachments.v1"
IDENTITY = re.compile(r"[\da-f]{32}", re.ASCII)
PROFILE = re.compile(r"[a-z][a-z\d]*(?:-[a-z\d]+)*", re.ASCII)
PATH_PART = re.compile(r"[A-Za-z\d_.-]+", re.ASCII)
TOOL = ["dotnet", "tool", "run", "hexalith-module", "--"]
ARTIFACTS = ("test-result.json", "attachments.json", "attachment-withdrawals.json")
EVIDENCE_FILES = frozenset((*ARTIFACTS, "invocation.json", "execution.json"))
# Every exact down attempt keeps its own record; a later attempt never replaces an earlier one.
CLEANUP_RECORD = "cleanup-{}.json"
MAX_CLEANUP_RECORDS = 99
PROCESS_SCHEMA = "hexalith.module.ci-owner-process.v1"
PROCESS_RECORD = "hexalith-ci-owner.process.json"
EXECUTION_SCHEMA = "hexalith.module.ci-integration-execution.v1"
CLEANUP_SCHEMA = "hexalith.module.ci-integration-cleanup.v1"
# The hosted runner signals only the step process: SIGINT, SIGTERM 7.5 s later, and a process-tree kill 2.5 s
# after that. The helper escalates inside that window and leaves exact cleanup to the always() finalizer.
CANCELLATION_ESCALATION_SECONDS = 6.0
CANCELLATION_FINAL_SECONDS = 8.5
# Every bounded wait on the timeout path. The helper timeout leaves room for all of them inside the integration step,
# and for them plus the always() finalizer step inside the job (domain-ci-v2.yml; the validator derives from these).
VERIFY_TOOL_SECONDS = 30
TIMEOUT_STOP_SECONDS = 120
POST_KILL_WAIT_SECONDS = 10
SESSION_SIGNAL_WAIT_SECONDS = 5.0
DOWN_TIMEOUT_SECONDS = 150
RESERVE_MARGIN_SECONDS = 30
FINALIZER_STEP_SECONDS = 240
JOB_SETUP_ALLOWANCE_SECONDS = 60
MINIMUM_TIMEOUT_SECONDS = 60
MAXIMUM_TIMEOUT_SECONDS = 86400
# Two escalating terminations (tool first, then the remaining selection), each SIGINT, SIGTERM and SIGKILL.
FINALIZE_RESERVE_SECONDS = 2 * 3 * int(SESSION_SIGNAL_WAIT_SECONDS) + VERIFY_TOOL_SECONDS + DOWN_TIMEOUT_SECONDS
STEP_RESERVE_SECONDS = (VERIFY_TOOL_SECONDS + TIMEOUT_STOP_SECONDS + POST_KILL_WAIT_SECONDS + FINALIZE_RESERVE_SECONDS
                        + RESERVE_MARGIN_SECONDS)
DEFAULT_STEP_TIMEOUT_MINUTES = 40
DEFAULT_TIMEOUT_SECONDS = DEFAULT_STEP_TIMEOUT_MINUTES * 60 - STEP_RESERVE_SECONDS
OWNER_RUN_TAG = "HEXALITH_G4_RUN_ID"
STDOUT_BYTES = 16 * 1024 * 1024
STDERR_EXCERPT_CHARACTERS = 4096
# The tool runs only after the helper durably recorded its new session; an orphaned gate exits without launching.
GATE = ["/bin/sh", "-c", 'IFS= read -r go || exit 125; [ "$go" = 1 ] || exit 125; exec "$@" </dev/null', "hexalith-ci-gate"]
# Keywords match inside camelCase keys (dbPassword, secretKey): a following capital starts a new word. A .NET
# CancellationToken parameter carries no secret, so its stack frames keep their file and line.
SECRET_TEXT = re.compile(
    r"(?i)(?<!cancellation)(authorization|bearer|password|passwd|secret|token|api[-_]?key|credential)s?(?-i:(?![a-z]))"
    r"[^\n]*")
OPAQUE_TEXT = re.compile(r"[A-Za-z\d+/=_-]{40,}", re.ASCII)
FIXED_METADATA_BYTES = 4 * 1024 * 1024
JSON_DIAGNOSTIC_BYTES = 1024 * 1024
DIAGNOSTICS = {
    "lifecycle": ("lifecycle", ".json", JSON_DIAGNOSTIC_BYTES),
    "termination": ("termination", ".json", JSON_DIAGNOSTIC_BYTES),
    "executing-tool": ("executing-tool", ".json", JSON_DIAGNOSTIC_BYTES),
    "native-report": ("native", ".trx", 4 * 1024 * 1024),
    "functional-observations": ("functional-observations", ".json", JSON_DIAGNOSTIC_BYTES),
}


def ci_context() -> dict:
    names = ("GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_JOB")
    values = {name: os.environ.get(name, "") for name in names}
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
        or os.environ.get("RUNNER_OS") != "Linux"
        or not all(values.values())
        or not re.fullmatch(r"[1-9]\d*", values["GITHUB_RUN_ATTEMPT"], re.ASCII)
    ):
        raise ValueError("integration requires complete disposable Linux GitHub-hosted job identity")
    return {
        "kind": "ci",
        "repository": values["GITHUB_REPOSITORY"],
        "workflowRunId": values["GITHUB_RUN_ID"],
        "workflowAttempt": int(values["GITHUB_RUN_ATTEMPT"]),
        "jobId": values["GITHUB_JOB"],
        "runnerKind": "github-hosted",
        "operatingSystem": "Linux",
        "disposable": True,
    }


def job_root(name: str) -> Path:
    value = os.environ.get(name, "")
    if not value or not Path(value).is_absolute():
        raise ValueError("integration requires absolute job workspace and temporary roots")
    root = real_path(Path(value))
    if not root.is_dir():
        raise ValueError("integration requires existing job workspace and temporary roots")
    return root


def bounded_path(path: Path, anchor: Path) -> Path:
    if ".." in path.parts:
        raise ValueError("integration paths cannot traverse parent directories")
    absolute = path if path.is_absolute() else Path.cwd() / path
    if not absolute.is_relative_to(anchor):
        raise ValueError("integration path is outside its fixed job root")
    parts = absolute.relative_to(anchor).parts
    if any(PATH_PART.fullmatch(part) is None or part in (".", "..") for part in parts):
        raise ValueError("integration output path contains an unsupported component")
    if any(part.is_symlink() for part in (absolute, *absolute.parents)):
        raise ValueError("integration paths cannot traverse links")
    return absolute


def owner_slot_receipt(temporary: Path, profile: str) -> Path:
    if not isinstance(profile, str) or len(profile) > 63 or PROFILE.fullmatch(profile) is None:
        raise ValueError("integration owner slot requires a valid ASCII profile identifier")
    return bounded_path(temporary / OWNERS_DIRECTORY / profile / OWNER_RECEIPT, temporary)


def is_owner_slot_receipt(receipt: Path, temporary: Path) -> bool:
    if ".." in receipt.parts or not receipt.is_absolute() or not receipt.is_relative_to(temporary):
        return False
    relative = receipt.relative_to(temporary)
    return (
        len(relative.parts) == 3
        and relative.parts[0] == OWNERS_DIRECTORY
        and relative.parts[2] == OWNER_RECEIPT
        and len(relative.parts[1]) <= 63
        and PROFILE.fullmatch(relative.parts[1]) is not None
        and receipt == temporary / OWNERS_DIRECTORY / relative.parts[1] / OWNER_RECEIPT
    )


def is_allowed_receipt(receipt: Path, temporary: Path) -> bool:
    if receipt == temporary / OWNER_RECEIPT:
        return True
    return is_owner_slot_receipt(receipt, temporary)


def checked_paths(root: Path, receipt: Path, evidence: Path) -> tuple[Path, Path, Path]:
    workspace = job_root("GITHUB_WORKSPACE")
    root = real_path(root)
    if not root.is_relative_to(workspace):
        raise ValueError("integration tool must execute inside the checked-out workspace")
    temporary = job_root("RUNNER_TEMP")
    if not is_allowed_receipt(receipt, temporary):
        raise ValueError("integration requires the fixed job-temporary ownership receipt")
    receipt = bounded_path(receipt, temporary)
    evidence = bounded_path(evidence, workspace)
    if not evidence.is_relative_to(workspace / "TestResults"):
        raise ValueError("integration evidence must stay under workspace/TestResults")
    return root, receipt, evidence


def open_directory(anchor: Path, directory: Path, *, create: bool = True) -> int:
    """Create/open each component relative to a held root without following links."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    held = os.open(anchor, flags)
    try:
        for part in directory.relative_to(anchor).parts:
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=held)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=held)
            os.close(held)
            held = child
        return held
    except BaseException:
        os.close(held)
        raise


def verify_tool(root: Path) -> None:
    manifest = real_path(root / ".config" / "dotnet-tools.json")
    document = read_json(manifest.read_text(encoding="utf-8"))
    tool = document.get("tools", {}).get("hexalith.builds.module.cli", {})
    version = tool.get("version", "")
    if (
        document.get("isRoot") is not True
        or tool.get("rollForward") is not False
        or tool.get("commands") != ["hexalith-module"]
        or not isinstance(version, str)
        or not re.fullmatch(r"\d+\.\d+\.\d+(?:-[\dA-Za-z.-]+)?", version, re.ASCII)
    ):
        raise ValueError("integration requires an exact local module tool pin")
    completed = subprocess.run(
        TOOL + ["--version"],  # nosec B603 # nosemgrep -- fixed executable and literal version-query arguments.
        cwd=root,
        capture_output=True,
        text=True,
        timeout=VERIFY_TOOL_SECONDS,
        check=False,
    )
    if completed.returncode or completed.stdout.strip().split("+", 1)[0] != version:
        raise ValueError("executing module tool differs from the exact local pin")


def verify_preparation() -> None:
    environment = {key: os.environ.get(key, "") for key in _prepare.KEYS}
    if any(not value for value in environment.values()):
        raise ValueError("integration requires the verified package/Release build preparation")
    workspace = Path(environment["CustomAfterMicrosoftCommonProps"]).parent.parent
    result = {
        "status": "prepared",
        "outcome": {"exitCode": "Success"},
        "runId": None,
        "buildPreparation": {
            "workspace": str(workspace),
            "mode": "package",
            "mappingHash": environment["HEXALITH_SOURCE_MAPPING_HASH"],
            "environment": environment,
        },
    }
    _prepare.verified_environment(result, workspace)


def prepared_release_arguments() -> list[str]:
    """Require the prior shared build's path and independent Actions output digest."""
    digest = os.environ.get("CI_PREPARED_NATIVE_BUILD_SHA256", "")
    value = os.environ.get("CI_PREPARED_NATIVE_BUILD", "")
    candidate = Path(value)
    if not candidate.is_absolute() or re.fullmatch(r"[a-f0-9]{64}", digest, re.ASCII) is None:
        raise ValueError("runner-owned integration requires the audited Release build receipt and SHA-256")
    temporary = job_root("RUNNER_TEMP")
    receipt = bounded_path(candidate, temporary)
    parts = receipt.relative_to(temporary).parts
    if (str(receipt) != value or len(parts) != 3 or not parts[0].startswith("hexalith-native-build-")
            or parts[1:] != ("prepared", "receipt.json") or not receipt.is_file()):
        raise ValueError("runner-owned integration requires a receipt at the shared build's reserved path")
    # The pinned tool independently verifies the receipt digest, source, selected
    # profile, package graph and Release inventory before any owner allocation.
    return ["--prepared-native-build=" + value, "--prepared-native-build-sha256=" + digest]


def read_owner_artifact(path: Path) -> bytes:
    """Admit exact private owner bytes once through held, unlinked directory components."""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("owner artifact requires an absolute bounded path")
    held = open_directory(Path(path.anchor), path.parent, create=False)
    try:
        return read_private_artifact(held, path.name, FIXED_METADATA_BYTES)
    finally:
        os.close(held)


def receipt_owner(receipt: Path, expected_context: dict) -> dict:
    owner = read_json(read_owner_artifact(receipt).decode("utf-8"))
    if owner.get("schema") != SCHEMA or owner.get("executionContext") != expected_context:
        raise ValueError("CI receipt belongs to another repository, run, attempt or job")
    identities = [owner.get(key) for key in ("runId", "attemptId", "environmentId")]
    if (
        any(not isinstance(value, str) or not IDENTITY.fullmatch(value) for value in identities)
        or len(set(identities)) != 3
    ):
        raise ValueError("CI receipt has invalid exact owner identities")
    state = Path(owner.get("stateDirectory", ""))
    expected = (
        Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))) / "hexalith-builds" / "g4-runs"
    )
    if not state.is_absolute() or state != expected.absolute() or ".." in state.parts:
        raise ValueError("CI receipt uses an unexpected owner metadata root")
    for path in (state / (owner["runId"] + ".json"), state / "diagnostics" / owner["runId"] / "owner.json"):
        try:
            body = read_owner_artifact(path)
        except FileNotFoundError:
            continue
        recorded = read_json(body.decode("utf-8"))
        if any(
            recorded.get(key) != owner[key] for key in ("runId", "attemptId", "environmentId", "executionContext")
        ):
            raise ValueError("durable owner metadata differs from the receipt")
    return owner


def evidence_directory(directory: Path) -> int:
    """Hold the bounded workspace evidence directory without following links."""
    workspace = job_root("GITHUB_WORKSPACE")
    directory = bounded_path(directory, workspace)
    if not directory.is_relative_to(workspace / "TestResults"):
        raise ValueError("integration evidence must stay under workspace/TestResults")
    return open_directory(workspace, directory)


def publish_json(held: int, filename: str, value: dict, *, replace: bool) -> None:
    """Write complete fsynced private bytes, then atomically publish them; never follow, truncate or replace a link."""
    body = (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")
    try:
        existing = os.stat(filename, dir_fd=held, follow_symlinks=False)
    except FileNotFoundError:
        existing = None
    if existing is not None and not replace:
        raise FileExistsError(errno.EEXIST, "integration evidence record already exists")
    if existing is not None and (not stat.S_ISREG(existing.st_mode) or existing.st_nlink != 1):
        raise ValueError("integration evidence must be a private regular file")
    temporary = ".evidence-" + uuid.uuid4().hex + ".tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK,
                         mode=0o600, dir_fd=held)
    try:
        write_complete_evidence(descriptor, body)
        if replace:
            os.replace(temporary, filename, src_dir_fd=held, dst_dir_fd=held)
        else:
            rename_without_replacement(held, temporary, filename)
    finally:
        try:
            os.unlink(temporary, dir_fd=held)
        except FileNotFoundError:
            pass


def write_complete_evidence(descriptor: int, body: bytes) -> None:
    """Finish and fsync a new private evidence snapshot before its name can change."""
    with os.fdopen(descriptor, "wb") as output:
        observed = os.fstat(output.fileno())
        if not stat.S_ISREG(observed.st_mode) or observed.st_nlink != 1 or observed.st_mode & 0o077:
            raise ValueError("integration evidence must be a private regular file")
        if output.write(body) != len(body):
            raise ValueError("integration evidence write was incomplete")
        output.flush()
        os.fsync(output.fileno())


def write_evidence(directory: Path, filename: str, value: dict) -> None:
    if filename not in EVIDENCE_FILES:
        raise ValueError("integration evidence filename is not allowlisted")
    held = evidence_directory(directory)
    try:
        publish_json(held, filename, value, replace=True)
    finally:
        os.close(held)


def write_cleanup_record(directory: Path, value: dict, filename: str | None = None) -> str:
    """Publish one exact-down attempt under its own name, or atomically complete that same attempt's record."""
    held = evidence_directory(directory)
    try:
        if filename is not None:
            if filename not in {CLEANUP_RECORD.format(number) for number in range(1, MAX_CLEANUP_RECORDS + 1)}:
                raise ValueError("cleanup evidence record name is not allowlisted")
            publish_json(held, filename, value, replace=True)
            return filename
        for number in range(1, MAX_CLEANUP_RECORDS + 1):
            candidate = CLEANUP_RECORD.format(number)
            try:
                publish_json(held, candidate, value, replace=False)
            except FileExistsError:
                continue
            return candidate
        raise ValueError("cleanup evidence attempt limit reached")
    finally:
        os.close(held)


def stderr_record(stderr) -> dict:
    """Retain bounded, redacted, printable stderr with its full size and digest; never raw credentials."""
    if stderr is None:
        body = b""
    elif isinstance(stderr, bytes):
        body = stderr
    else:
        body = str(stderr).encode("utf-8", "replace")
    text = body.decode("utf-8", "replace")
    # Redact the whole text first, so a secret that straddles the excerpt boundary cannot survive the slice.
    redacted = OPAQUE_TEXT.sub("<redacted>", SECRET_TEXT.sub(lambda match: match.group(1) + " <redacted>", text))
    tail = redacted[-STDERR_EXCERPT_CHARACTERS:]
    printable = "".join(character if character in "\n\t" or 32 <= ord(character) < 127 else "?" for character in tail)
    return {"bytes": len(body), "sha256": hashlib.sha256(body).hexdigest(), "excerpt": printable,
            "truncated": len(tail) < len(redacted), "redacted": True}


def parsed_output(output: str):
    """Parse tool JSON; non-JSON or non-object output is an explicit unverified observation, never an exception."""
    try:
        value = read_json(output)
    except (ValueError, TypeError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def read_private_artifact(directory: int, filename: str, maximum: int) -> bytes:
    """Read a bounded private regular file relative to an already held owner directory."""
    descriptor = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_uid != os.geteuid()
            or before.st_mode & 0o077 or not 0 < before.st_size <= maximum
        ):
            raise ValueError("declared diagnostic is not a bounded private regular file")
        body = stream.read(maximum + 1)
        after = os.fstat(stream.fileno())
        if len(body) != before.st_size or any(
            getattr(before, key) != getattr(after, key)
            for key in ("st_dev", "st_ino", "st_mode", "st_nlink", "st_uid", "st_size", "st_mtime_ns", "st_ctime_ns")
        ):
            raise ValueError("declared diagnostic changed during collection")
        return body


def promote_diagnostic(directory: int, temporary: str, filename: str) -> None:
    """Atomically move complete diagnostic bytes without replacement or a two-hard-link interruption window."""
    rename_without_replacement(directory, temporary, filename)


def rename_without_replacement(directory: int, temporary: str, filename: str) -> None:
    """Linux renameat2(RENAME_NOREPLACE) within one held directory."""
    if sys.platform != "linux":
        raise OSError(errno.ENOSYS, "atomic diagnostic publication requires the supported Linux runner")
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError:
        raise OSError(errno.ENOSYS, "atomic diagnostic publication is unavailable") from None
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    # Linux RENAME_NOREPLACE=1: https://man7.org/linux/man-pages/man2/rename.2.html
    if rename(directory, temporary.encode("ascii"), directory, filename.encode("ascii"), 1) != 0:
        raise OSError(ctypes.get_errno(), "atomic diagnostic publication refused")


def write_complete_diagnostic(descriptor: int, body: bytes) -> None:
    """Finish and fsync a new private snapshot before its name can become final."""
    with os.fdopen(descriptor, "wb") as output:
        observed = os.fstat(output.fileno())
        if not stat.S_ISREG(observed.st_mode) or observed.st_nlink != 1 or observed.st_mode & 0o077:
            raise ValueError("retained diagnostic is not a private regular file")
        if output.write(body) != len(body):
            raise ValueError("diagnostic write was incomplete")
        output.flush()
        os.fsync(output.fileno())


def write_diagnostic(evidence: Path, filename: str, body: bytes, maximum: int) -> None:
    """Publish immutable sanitized bytes; an existing identical private file is a retry."""
    if not any(re.fullmatch(prefix + r"-[a-f0-9]{64}" + re.escape(suffix), filename, re.ASCII)
               for prefix, suffix, _ in DIAGNOSTICS.values()):
        raise ValueError("diagnostic filename is not a published content-addressed form")
    workspace = job_root("GITHUB_WORKSPACE")
    evidence = bounded_path(evidence, workspace)
    if not evidence.is_relative_to(workspace / "TestResults"):
        raise ValueError("integration evidence must stay under workspace/TestResults")
    held = open_directory(workspace, evidence)
    temporary = ".diagnostic-" + uuid.uuid4().hex + ".tmp"
    created = False
    try:
        try:
            existing = read_private_artifact(held, filename, maximum)
        except FileNotFoundError:
            pass
        else:
            if existing != body:
                raise ValueError("retained diagnostic differs from its immutable content")
            return
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK,
                             mode=0o600, dir_fd=held)
        created = True
        write_complete_diagnostic(descriptor, body)
        try:
            promote_diagnostic(held, temporary, filename)
        except FileExistsError:
            if read_private_artifact(held, filename, maximum) != body:
                raise ValueError("concurrent diagnostic publication differs from its immutable content")
    finally:
        try:
            try:
                if created:
                    os.unlink(temporary, dir_fd=held)
            except FileNotFoundError:
                pass
        finally:
            os.close(held)


def validate_diagnostic_owner(result: dict, owner: dict) -> None:
    """Require the published result's exact receipt-bound package owner."""
    bindings = result.get("bindings", {})
    if not isinstance(bindings, dict) or any(not isinstance(bindings.get(key), dict) for key in ("run", "environment")):
        raise ValueError("declared diagnostic bindings are unavailable")
    if (
        result.get("schema") != "hexalith.test-result.v1"
        or result.get("policyId") != "hexalith.platform.candidate-and-attachment-policy.v1"
        or any(bindings.get("run", {}).get(key) != owner[key] for key in ("runId", "attemptId", "environmentId"))
        or bindings["run"].get("ownerRunId") != owner["runId"] or bindings["run"].get("role") != "owner"
        or bindings["environment"].get("mode") != "package"
        or bindings.get("environment", {}).get("executionContext") != owner["executionContext"]
    ):
        raise ValueError("declared diagnostics belong to a foreign result")


def validate_diagnostic_attached(result: dict, owner: dict, attached_run_id: str, attempt_id: str | None = None) -> None:
    """Require the published attached result's exact receipt-bound package owner and attached identity."""
    bindings = result.get("bindings", {})
    if not isinstance(bindings, dict) or any(not isinstance(bindings.get(key), dict) for key in ("run", "environment")):
        raise ValueError("declared attached diagnostic bindings are unavailable")
    run = bindings["run"]
    observed_attempt = run.get("attemptId")
    if (
        result.get("schema") != "hexalith.test-result.v1"
        or result.get("policyId") != "hexalith.platform.candidate-and-attachment-policy.v1"
        or not isinstance(attached_run_id, str) or not IDENTITY.fullmatch(attached_run_id)
        or attached_run_id == owner["runId"]
        or run.get("runId") != attached_run_id
        or run.get("ownerRunId") != owner["runId"]
        or run.get("environmentId") != owner["environmentId"]
        or run.get("role") != "attached"
        or not isinstance(observed_attempt, str) or not IDENTITY.fullmatch(observed_attempt)
        or observed_attempt == owner["attemptId"]
        or (attempt_id is not None and observed_attempt != attempt_id)
        or bindings["environment"].get("mode") != "package"
        or bindings["environment"].get("executionContext") != owner["executionContext"]
    ):
        raise ValueError("declared attached diagnostics belong to a foreign result")


def declared_diagnostic_reference(reference: dict, identities: set[str], filenames: set[str]) -> tuple[str, str, int, str]:
    """Validate one unique published redacted content-addressed reference."""
    if not isinstance(reference, dict) or set(reference) != {"id", "classification", "redacted", "reference", "contentIdentity"}:
        raise ValueError("declared diagnostic does not match the published fields")
    identity = reference["id"]
    if not isinstance(identity, str) or identity not in DIAGNOSTICS or identity in identities:
        raise ValueError("declared diagnostic identity is unsupported or duplicated")
    prefix, suffix, maximum = DIAGNOSTICS[identity]
    filename = reference["reference"]
    match = re.fullmatch(prefix + r"-([a-f0-9]{64})" + re.escape(suffix), filename, re.ASCII) if isinstance(filename, str) else None
    if (
        reference["classification"] != "internal" or reference["redacted"] is not True
        or match is None or reference["contentIdentity"] != "sha256:" + match[1] or filename in filenames
    ):
        raise ValueError("declared diagnostic classification, filename or digest is invalid")
    return identity, filename, maximum, match[1]


def declared_diagnostics(result: dict, owner: dict, *, attached_run_id: str | None = None,
                         attempt_id: str | None = None) -> list[tuple[str, str, int, str]]:
    """Accept only the published redacted diagnostic IDs bound to this receipt's owner or its attached run."""
    references = result.get("diagnostics", [])
    if not isinstance(references, list) or len(references) > len(DIAGNOSTICS):
        raise ValueError("declared diagnostic count is invalid")
    if not references:
        return []
    if attached_run_id is None:
        validate_diagnostic_owner(result, owner)
    else:
        validate_diagnostic_attached(result, owner, attached_run_id, attempt_id)
    selected = []
    identities = set()
    filenames = set()
    for reference in references:
        identity, filename, maximum, digest = declared_diagnostic_reference(reference, identities, filenames)
        identities.add(identity)
        filenames.add(filename)
        selected.append((identity, filename, maximum, digest))
    return selected


def retain_declared_diagnostics(held: int, result: dict, owner: dict, evidence: Path, *,
                                attached_run_id: str | None = None, attempt_id: str | None = None) -> None:
    expected_run_id = owner["runId"] if attached_run_id is None else attached_run_id
    retained = []
    for identity, filename, maximum, digest in declared_diagnostics(result, owner, attached_run_id=attached_run_id, attempt_id=attempt_id):
        body = read_private_artifact(held, filename, maximum)
        if hashlib.sha256(body).hexdigest() != digest:
            raise ValueError("declared diagnostic bytes differ from their content identity")
        if identity == "executing-tool":
            manifest = read_json(body.decode("utf-8"))
            binaries = manifest.get("binaries")
            tool = result.get("bindings", {}).get("tool", {})
            if (set(manifest) != {"schema", "algorithm", "binaries"} or manifest.get("schema") != "hexalith.executing-tool-manifest.v1" or manifest.get("algorithm") != "sha256"
                or not isinstance(tool, dict) or tool.get("state") != "populated" or tool.get("name") != "hexalith-module" or tool.get("contentIdentity") != "sha256:" + digest
                or not isinstance(binaries, list) or len(binaries) != 2
                or [item.get("name") for item in binaries if isinstance(item, dict)] != ["Hexalith.Builds.Module.Cli.dll", "Hexalith.Builds.Tooling.dll"]
                or any(set(item) != {"name", "contentIdentity"} or not isinstance(item.get("contentIdentity"), str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", item.get("contentIdentity", ""), re.ASCII) for item in binaries)):
                raise ValueError("executing binary manifest differs from the owner's tool binding")
        elif identity != "native-report" and read_json(body.decode("utf-8")).get("runId") != expected_run_id:
            raise ValueError("declared diagnostic bytes belong to another owner")
        retained.append((filename, body, maximum))
    for filename, body, maximum in retained:
        write_diagnostic(evidence, filename, body, maximum)


def existing_owner_slot_names(temporary: Path) -> set[str]:
    slots_root = temporary / OWNERS_DIRECTORY
    if slots_root.is_symlink():
        raise ValueError("owner slot directory cannot be a symlink")
    if not slots_root.is_dir():
        return set()
    return {
        entry.name
        for entry in slots_root.iterdir()
        if not entry.is_symlink() and entry.is_dir() and len(entry.name) <= 63 and PROFILE.fullmatch(entry.name) is not None
    }


def retain_attached_artifacts(owner: dict, attachments_doc: dict, owner_evidence: Path, *,
                              attached_evidence: dict[str, Path] | None = None,
                              slot_evidence_root: Path | None = None) -> None:
    if (not isinstance(attachments_doc, dict) or attachments_doc.get("schema") != ATTACHMENTS_SCHEMA
            or attachments_doc.get("ownerRunId") != owner["runId"]
            or not isinstance(attachments_doc.get("attachments"), list)):
        raise ValueError("owner attachments metadata cannot be verified")
    workspace = job_root("GITHUB_WORKSPACE")
    temporary = job_root("RUNNER_TEMP")
    owner_dir = bounded_path(owner_evidence, workspace)
    reserved_dirs: set[Path] = {owner_dir}
    slot_names = existing_owner_slot_names(temporary)
    if slot_evidence_root is not None:
        slot_root = bounded_path(slot_evidence_root, workspace)
        for name in slot_names:
            reserved_dirs.add(bounded_path(slot_root / name, workspace))
    elif owner_dir.name in slot_names:
        for name in slot_names:
            reserved_dirs.add(bounded_path(owner_dir.parent / name, workspace))
    seen_runs: set[str] = set()
    seen_profiles: set[str] = set()
    seen_destinations: set[Path] = set()
    for entry in attachments_doc["attachments"]:
        if not isinstance(entry, dict):
            raise ValueError("owner attachments entry is malformed")
        attached_run_id = entry.get("attachedRunId")
        if (entry.get("ownerRunId") != owner["runId"]
                or entry.get("environmentId") != owner["environmentId"]
                or not isinstance(attached_run_id, str) or not IDENTITY.fullmatch(attached_run_id)
                or attached_run_id == owner["runId"] or attached_run_id in seen_runs):
            raise ValueError("attached diagnostic record belongs to a foreign or duplicated owner attachment")
        seen_runs.add(attached_run_id)
        execution = entry.get("execution")
        if execution is None:
            continue
        if not isinstance(execution, dict):
            raise ValueError("attached execution metadata is malformed")
        profile = execution.get("profile")
        if not isinstance(profile, str) or len(profile) > 63 or PROFILE.fullmatch(profile) is None:
            raise ValueError("attached execution profile is invalid")
        if profile in seen_profiles:
            raise ValueError("duplicate attached profile in owner attachments")
        seen_profiles.add(profile)
        attempt_id = execution.get("attemptId")
        if attempt_id is not None and (not isinstance(attempt_id, str) or not IDENTITY.fullmatch(attempt_id)
                                       or attempt_id == owner["attemptId"]):
            raise ValueError("attached diagnostic record has an invalid attempt identity")
        if attached_evidence is not None:
            if profile not in attached_evidence:
                raise ValueError("attached profile is outside the planned attached evidence allowlist")
            destination = bounded_path(attached_evidence[profile], workspace)
        elif slot_evidence_root is not None:
            destination = bounded_path(slot_evidence_root / profile, workspace)
        else:
            continue
        if (not destination.is_relative_to(workspace / "TestResults")
                or destination in reserved_dirs
                or destination in seen_destinations):
            raise ValueError("attached evidence destination collides with owner or sibling evidence")
        seen_destinations.add(destination)
        directory = Path(owner["stateDirectory"]) / "diagnostics" / attached_run_id
        try:
            held = open_directory(Path(directory.anchor), directory, create=False)
        except FileNotFoundError:
            continue
        try:
            try:
                body = read_private_artifact(held, "test-result.json", FIXED_METADATA_BYTES)
            except FileNotFoundError:
                continue
            value = read_json(body.decode("utf-8"))
            validate_diagnostic_attached(value, owner, attached_run_id, attempt_id)
            retain_declared_diagnostics(held, value, owner, destination,
                                        attached_run_id=attached_run_id, attempt_id=attempt_id)
            write_evidence(destination, "test-result.json", value)
        finally:
            os.close(held)


def retain_artifacts(owner: dict, evidence: Path, *, attached_evidence: dict[str, Path] | None = None,
                     slot_evidence_root: Path | None = None) -> None:
    directory = Path(owner["stateDirectory"]) / "diagnostics" / owner["runId"]
    try:
        held = open_directory(Path(directory.anchor), directory, create=False)
    except FileNotFoundError:
        return
    try:
        result = None
        attachments_doc = None
        for filename in ARTIFACTS:
            try:
                body = read_private_artifact(held, filename, FIXED_METADATA_BYTES)
            except FileNotFoundError:
                continue
            value = read_json(body.decode("utf-8"))
            write_evidence(evidence, filename, value)
            if filename == "test-result.json":
                result = value
            elif filename == "attachments.json":
                attachments_doc = value
        retain_declared_diagnostics(held, result or {}, owner, evidence)
        if attachments_doc is not None and (attached_evidence is not None or slot_evidence_root is not None):
            retain_attached_artifacts(owner, attachments_doc, evidence, attached_evidence=attached_evidence,
                                      slot_evidence_root=slot_evidence_root)
    finally:
        os.close(held)


def cleanup_verified(completed: subprocess.CompletedProcess, result: dict, owner: dict) -> bool:
    if not isinstance(result, dict):
        return False
    remaining = result.get("remainingResources")
    outcome = result.get("outcome")
    inventories = ("containerIds", "processIds", "workspaceIds", "claimIds", "discoveryFailures")
    verified = (
        isinstance(remaining, dict)
        and remaining.get("unverified") is False
        and all(remaining.get(key) == [] for key in inventories)
    )
    return (
        completed.returncode == 0
        and result.get("runId") == owner["runId"]
        and isinstance(outcome, dict)
        and outcome.get("exitCode") == "Success"
        and verified
    )


def retained_safely(owner: dict, evidence: Path, *, attached_evidence: dict[str, Path] | None = None,
                    slot_evidence_root: Path | None = None) -> bool:
    """Retain declared diagnostics after an exact down; a refusal is classified and never hides cleanup."""
    try:
        retain_artifacts(owner, evidence, attached_evidence=attached_evidence, slot_evidence_root=slot_evidence_root)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        print("run-module-integration: declared diagnostic retention refused after exact cleanup ("
              + type(error).__name__ + ")", file=sys.stderr)
        return False
    return True


def process_record_path(receipt: Path) -> Path:
    return receipt.with_name(PROCESS_RECORD)


def boot_identity() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return ""


def process_identity(pid: int) -> dict | None:
    """Return the live process group, session and start time; exited and zombie processes have none."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except (FileNotFoundError, ProcessLookupError, NotADirectoryError):
        return None
    except PermissionError:
        return None
    fields = text.rpartition(")")[2].split()
    if len(fields) < 20 or fields[0] in ("Z", "X"):
        return None
    return {"parent": int(fields[1]), "processGroup": int(fields[2]), "session": int(fields[3]), "startTime": fields[19]}


def write_process_record(receipt: Path, context: dict, pid: int) -> dict:
    """Durably bind the integration tool's new session to this exact job before the tool may run."""
    identity = process_identity(pid)
    if identity is None or identity["session"] != pid or identity["processGroup"] != pid:
        raise ValueError("integration tool did not start in its own session")
    record = {"schema": PROCESS_SCHEMA, "executionContext": context, "pid": pid, "processGroup": pid, "session": pid,
              "startTime": identity["startTime"], "bootId": boot_identity()}
    path = process_record_path(receipt)
    held = open_directory(job_root("RUNNER_TEMP"), path.parent)
    try:
        publish_json(held, path.name, record, replace=False)
    finally:
        os.close(held)
    return record


def read_process_record(path: Path, context: dict) -> dict:
    record = read_json(real_path(path).read_text(encoding="utf-8"))
    if (
        not isinstance(record, dict) or record.get("schema") != PROCESS_SCHEMA or record.get("executionContext") != context
        or any(not isinstance(record.get(key), int) or record[key] <= 1 for key in ("pid", "processGroup", "session"))
        or not record["pid"] == record["processGroup"] == record["session"]
        or not isinstance(record.get("startTime"), str) or not record["startTime"].isdigit()
    ):
        raise ValueError("integration process record belongs to another job or is malformed")
    return record


def session_identities(record: dict) -> dict[int, dict]:
    """Map every live member of the recorded tool session to its identity; a reused session or other boot has none."""
    if record.get("bootId") and record["bootId"] != boot_identity():
        return {}
    session = record["session"]
    leader = process_identity(session)
    if leader is not None and leader["session"] == session and leader["startTime"] != record["startTime"]:
        # The recorded session ended and its number now belongs to an unrelated session.
        return {}
    members = {}
    for entry in os.scandir("/proc"):
        if entry.name.isdigit():
            identity = process_identity(int(entry.name))
            if identity is not None and identity["session"] == session:
                members[int(entry.name)] = identity
    return members


def session_processes(record: dict) -> dict[int, str]:
    """Every live recorded-session process with its start time."""
    return {pid: identity["startTime"] for pid, identity in session_identities(record).items()}


def tool_processes(record: dict) -> dict[int, str]:
    """Return the tool's own processes: the live gated muxer (session leader) and the tool it runs (its direct child)."""
    # Composed processes (AppHost, DCP, the native test host, sidecars) are started by the tool, so they are its
    # descendants and never the leader's direct children. Signals sent here reach only the tool, which records
    # attachment withdrawal before it stops them.
    members = session_identities(record)
    leader = members.get(record["session"])
    if leader is None or leader["startTime"] != record["startTime"]:
        return {}
    return {pid: identity["startTime"] for pid, identity in members.items()
            if pid == record["session"] or identity["parent"] == record["session"]}


def owned_process(pid: int, run_ids: str | set[str] | frozenset[str]) -> bool:
    """A process started with the owner's or an accepted attached run tag in its environment is an owned composed process."""
    ids = {run_ids} if isinstance(run_ids, str) else set(run_ids)
    try:
        environment = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return False
    entries = set(environment.split(b"\0"))
    return any((OWNER_RUN_TAG + "=" + run_id).encode("ascii") in entries for run_id in ids)


def unowned_survivors(record: dict, run_ids: str | set[str] | frozenset[str]) -> dict[int, str]:
    """Return the recorded-session processes that are neither owned composed processes nor their descendants."""
    # The exact down stops owned processes after it withdraws attachments; everything else (the tool, its orphans and
    # helpers that could allocate or hold provisioning.lock) must be gone before the finalizer decides.
    members = session_identities(record)
    owned = {pid for pid in members if owned_process(pid, run_ids)}

    def protected(pid: int) -> bool:
        seen = set()
        while pid in members and pid not in seen:
            if pid in owned:
                return True
            seen.add(pid)
            pid = members[pid]["parent"]
        return False

    return {pid: identity["startTime"] for pid, identity in members.items() if not protected(pid)}


def verified_attached_run_ids(owner: dict) -> set[str]:
    """Read verified attachedRunIds from the owner's private attachments.json, returning an empty set if absent/unreadable."""
    path = Path(owner["stateDirectory"]) / "diagnostics" / owner["runId"] / "attachments.json"
    try:
        body = read_owner_artifact(path)
    except (FileNotFoundError, NotADirectoryError, OSError, ValueError):
        return set()
    try:
        doc = read_json(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError, RecursionError):
        return set()
    if (not isinstance(doc, dict) or doc.get("schema") != ATTACHMENTS_SCHEMA
            or doc.get("ownerRunId") != owner["runId"]
            or not isinstance(doc.get("attachments"), list)):
        return set()
    run_ids: set[str] = set()
    for entry in doc["attachments"]:
        if not isinstance(entry, dict):
            continue
        attached_run_id = entry.get("attachedRunId")
        if (entry.get("ownerRunId") == owner["runId"]
                and entry.get("environmentId") == owner["environmentId"]
                and isinstance(attached_run_id, str)
                and IDENTITY.fullmatch(attached_run_id) is not None
                and attached_run_id != owner["runId"]):
            run_ids.add(attached_run_id)
    return run_ids


def signal_processes(processes: dict[int, str], session: int, number: int) -> None:
    """Signal each selected process individually; a departed or reused process identity is skipped."""
    for pid, start in sorted(processes.items()):
        identity = process_identity(pid)
        if identity is None or identity["session"] != session or identity["startTime"] != start:
            continue
        try:
            os.kill(pid, number)
        except ProcessLookupError:
            pass


def terminate_processes(select, session: int, wait: float | None = None) -> bool:
    """Interrupt, then terminate, then kill the currently selected processes; return True once none remains."""
    wait = SESSION_SIGNAL_WAIT_SECONDS if wait is None else wait
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL):
        targets = select()
        if not targets:
            return True
        signal_processes(targets, session, number)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if not select():
                return True
            time.sleep(0.05)
    return not select()


def signal_groups(groups, number: int) -> None:
    for group in sorted(set(groups)):
        try:
            os.killpg(group, number)
        except ProcessLookupError:
            pass


def unverified_allocation(evidence: Path, context: dict, job_status: str, reason: str) -> None:
    """Record that this job's allocation could not be verified, so cleanup stays non-success."""
    write_cleanup_record(evidence, {"schema": CLEANUP_SCHEMA, "status": "allocation-unverified", "reason": reason,
                                    "executionContext": context, "jobStatus": job_status, "verified": False})


def recorded_process(receipt: Path, evidence: Path, context: dict, job_status: str):
    """Return the job's process record, None when no tool was launched, or False when the record cannot be trusted."""
    process = process_record_path(receipt)
    if not (process.exists() or process.is_symlink()):
        return None
    try:
        return read_process_record(process, context)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        unverified_allocation(evidence, context, job_status, "integration-process-record-unverified")
        return False


def stopped(record: dict | None, select, evidence: Path, context: dict, job_status: str) -> bool:
    """Terminate the selected recorded-session processes; survivors leave the allocation unverified."""
    if record is None or terminate_processes(select, record["session"]):
        return True
    unverified_allocation(evidence, context, job_status, "integration-process-survived")
    return False


def finalize(root: Path, receipt: Path, evidence: Path, timeout: int = DOWN_TIMEOUT_SECONDS, job_status: str = "",
             *, attached_evidence: dict[str, Path] | None = None) -> int:
    context = ci_context()
    root, receipt, evidence = checked_paths(root, receipt, evidence)
    slot_evidence_root = evidence.parent if is_owner_slot_receipt(receipt, job_root("RUNNER_TEMP")) else None
    if job_status not in ("", "success", "failure", "cancelled"):
        raise ValueError("unsupported CI finalizer job status")
    record = recorded_process(receipt, evidence, context, job_status)
    # The tool could still write its receipt, allocate or hold provisioning.lock, so it always stops first.
    if record is False or not stopped(record, lambda: tool_processes(record), evidence, context, job_status):
        return 1
    if not receipt.exists():
        # Without a receipt nothing was allocated, so every other recorded-session process stops before the decision.
        if not stopped(record, lambda: session_processes(record), evidence, context, job_status):
            return 1
        # A tool orphaned by its muxer is not a leader's child; it could have written the receipt until it stopped.
        if not receipt.exists():
            write_cleanup_record(evidence, {"schema": CLEANUP_SCHEMA, "status": "not-allocated", "executionContext": context,
                                            "jobStatus": job_status, "verified": True})
            return 0
    owner = receipt_owner(receipt, context)
    protected_run_ids = {owner["runId"], *verified_attached_run_ids(owner)}
    # Owned composed and accepted attached processes stay for the exact down, which withdraws attachments before stopping them.
    if not stopped(record, lambda: unowned_survivors(record, protected_run_ids), evidence, context, job_status):
        return 1
    try:
        verify_tool(root)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, subprocess.SubprocessError) as error:
        # A missing, unexecutable or unverifiable tool is unverified cleanup; declared diagnostics are still retained.
        record_cleanup(evidence, {"schema": CLEANUP_SCHEMA, "status": "tool-unavailable", "reason": type(error).__name__,
                                  "runId": owner["runId"], "executionContext": context, "jobStatus": job_status,
                                  "verified": False})
        retained_safely(owner, evidence, attached_evidence=attached_evidence, slot_evidence_root=slot_evidence_root)
        return 1
    return exact_down(root, owner, evidence, context, job_status, timeout,
                      attached_evidence=attached_evidence, slot_evidence_root=slot_evidence_root)


def has_verified_cleanup(evidence: Path, context: dict) -> bool:
    """Return True when evidence already contains a verified cleanup record for this job."""
    try:
        workspace = job_root("GITHUB_WORKSPACE")
        directory = bounded_path(evidence, workspace)
        if not directory.is_relative_to(workspace / "TestResults"):
            return False
        held = open_directory(workspace, directory, create=False)
    except (FileNotFoundError, NotADirectoryError, OSError, ValueError):
        return False
    try:
        for number in range(1, MAX_CLEANUP_RECORDS + 1):
            candidate = CLEANUP_RECORD.format(number)
            try:
                body = read_private_artifact(held, candidate, FIXED_METADATA_BYTES)
            except (FileNotFoundError, OSError, ValueError):
                continue
            try:
                record = read_json(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, TypeError, RecursionError):
                continue
            if (isinstance(record, dict)
                    and record.get("schema") == CLEANUP_SCHEMA
                    and record.get("executionContext") == context
                    and record.get("verified") is True):
                return True
        return False
    finally:
        os.close(held)


def finalize_all(root: Path, evidence_root: Path, timeout: int = DOWN_TIMEOUT_SECONDS, job_status: str = "") -> int:
    """Finalize the legacy receipt and every created multi-profile owner slot within one shared deadline."""
    if job_status not in ("", "success", "failure", "cancelled"):
        raise ValueError("unsupported CI finalizer job status")
    if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout < 1:
        raise ValueError("finalizer timeout must be a positive whole number of seconds")
    temporary = job_root("RUNNER_TEMP")
    deadline = time.monotonic() + timeout
    failed = 0
    targets: list[tuple[str, Path, Path]] = []
    legacy = temporary / OWNER_RECEIPT
    if any(path.exists() or path.is_symlink() for path in (legacy, process_record_path(legacy))):
        targets.append(("legacy owner", legacy, evidence_root))
    slots_root = temporary / OWNERS_DIRECTORY
    if slots_root.is_symlink():
        print("run-module-integration: owner slot directory cannot be a symlink", file=sys.stderr)
        failed = 1
    elif slots_root.is_dir():
        for entry in sorted(slots_root.iterdir(), key=lambda item: item.name):
            if (entry.is_symlink() or not entry.is_dir() or len(entry.name) > 63
                    or PROFILE.fullmatch(entry.name) is None):
                print(f"run-module-integration: unexpected owner slot entry refused ({entry.name!r})", file=sys.stderr)
                failed = 1
                continue
            slot_receipt = entry / OWNER_RECEIPT
            slot_evidence = evidence_root / entry.name
            if not any(path.exists() or path.is_symlink() for path in (slot_receipt, process_record_path(slot_receipt))):
                continue
            targets.append((f"slot {entry.name!r}", slot_receipt, slot_evidence))
    elif slots_root.exists():
        print("run-module-integration: owner slot root must be a directory", file=sys.stderr)
        failed = 1
    if targets:
        context = ci_context()
        targets.sort(key=lambda item: 1 if has_verified_cleanup(item[2], context) else 0)
    for label, target_receipt, target_evidence in targets:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print(f"run-module-integration: {label} cleanup deadline exhausted", file=sys.stderr)
            failed = 1
            continue
        slot_timeout = max(1, min(timeout, int(remaining)))
        try:
            if finalize(root, target_receipt, target_evidence, timeout=slot_timeout, job_status=job_status):
                failed = 1
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, subprocess.SubprocessError) as error:
            print(f"run-module-integration: {label} cleanup failed ({type(error).__name__})", file=sys.stderr)
            failed = 1
    return failed


def record_cleanup(evidence: Path, value: dict, filename: str | None = None) -> str | None:
    """Best-effort cleanup evidence: a recording failure never prevents or hides the exact down."""
    try:
        return write_cleanup_record(evidence, value, filename)
    except (OSError, ValueError) as error:
        print(f"run-module-integration: cleanup evidence was not recorded ({type(error).__name__})", file=sys.stderr)
        return None


def run_down(command: list[str], *, cwd: Path, env: dict, timeout: int) -> subprocess.CompletedProcess:
    """Run one exact down like subprocess.run, in its own session; a timeout kills its process group."""
    # Output is decoded with replacement, so non-UTF-8 bytes are an unverified observation rather than an exception.
    child = subprocess.Popen(
        command,  # nosec B603 # nosemgrep -- fixed tool/options; canonical 128-bit run identity only.
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        start_new_session=True,
    )
    try:
        stdout, stderr = child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # No orphaned down may keep provisioning.lock against the always() finalizer's retry.
        signal_groups([child.pid], signal.SIGKILL)
        try:
            stdout, stderr = child.communicate(timeout=POST_KILL_WAIT_SECONDS)
        except subprocess.TimeoutExpired as abandoned:
            # A descendant in another process group still holds the pipes; never wait on it, but keep what was read.
            stdout, stderr = abandoned.stdout or b"", abandoned.stderr or b""
        raise subprocess.TimeoutExpired(command, timeout, output=stdout, stderr=stderr) from None  # nosemgrep -- a record only.
    output, errors = stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace")
    return subprocess.CompletedProcess(command, child.returncode, output, errors)  # nosemgrep -- a record, nothing executes.


def exact_down(root: Path, owner: dict, evidence: Path, context: dict, job_status: str, timeout: int,
               *, attached_evidence: dict[str, Path] | None = None, slot_evidence_root: Path | None = None) -> int:
    """Run one exact down for the receipt owner; its evidence is recorded around it but never gates it."""
    environment = os.environ.copy()
    environment["HEXALITH_CI_JOB_STATUS"] = job_status
    run_id = uuid.UUID(hex=owner["runId"]).hex
    command = TOOL + ["down", "--run-id=" + run_id, "--output=json"]
    attempt = {"schema": CLEANUP_SCHEMA, "status": "attempted", "runId": run_id, "executionContext": context,
               "jobStatus": job_status, "processExitCode": None, "outputParsed": False, "verified": False}
    record_name = record_cleanup(evidence, attempt)
    recorded = record_name is not None
    try:
        completed = run_down(command, cwd=root, env=environment, timeout=timeout)
    except subprocess.TimeoutExpired as expired:
        record_cleanup(evidence, {**attempt, "status": "timed-out", "timeoutSeconds": timeout,
                                  "stderr": stderr_record(expired.stderr)}, record_name)
        retained_safely(owner, evidence, attached_evidence=attached_evidence, slot_evidence_root=slot_evidence_root)
        return 1
    except OSError as error:
        # A missing or unexecutable tool is unverified cleanup; declared diagnostics are still retained.
        record_cleanup(evidence, {**attempt, "status": "tool-unavailable", "reason": type(error).__name__}, record_name)
        retained_safely(owner, evidence, attached_evidence=attached_evidence, slot_evidence_root=slot_evidence_root)
        return 1
    observed = {**attempt, "status": "completed", "processExitCode": completed.returncode,
                "stderr": stderr_record(completed.stderr)}
    record_name = record_cleanup(evidence, observed, record_name) or record_name
    result = parsed_output(completed.stdout)
    verified = result is not None and cleanup_verified(completed, result, owner)
    recorded = record_cleanup(evidence, {**observed, "outputParsed": result is not None, "result": result,
                                         "verified": verified}, record_name) is not None and recorded
    if not retained_safely(owner, evidence, attached_evidence=attached_evidence, slot_evidence_root=slot_evidence_root):
        return 1
    return 0 if verified and recorded else 1


def selected_manifest(root: Path, manifest: str, profiles: list[str]) -> Path:
    relative = Path(manifest)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("integration manifest must stay in the checked-out repository")
    resolved = real_path(root / relative)
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise ValueError("integration manifest must be a checked-out repository file")
    if not profiles or len(set(profiles)) != len(profiles):
        raise ValueError("integration requires nonempty unique declared package suites")
    if any(len(name) > 63 or PROFILE.fullmatch(name) is None for name in profiles):
        raise ValueError("integration profiles must satisfy the ASCII module-test identifier contract")
    document = read_json(resolved.read_text(encoding="utf-8"))
    declared = {test["name"]: test for module in document.get("modules", []) for test in module.get("tests", [])}
    if any(name not in declared or declared[name].get("mode") != "package" for name in profiles):
        raise ValueError("integration requires declared package suites")
    return resolved


def bounded_output(stream) -> str:
    stream.seek(0)
    return stream.read(STDOUT_BYTES + 1)[:STDOUT_BYTES].decode("utf-8", "replace")


def wait_for_child(child, timeout: float) -> bool:
    try:
        child.wait(timeout=max(timeout, 0))
    except subprocess.TimeoutExpired:
        return False
    return True


def execution_outcome(returncode: int | None, result: dict | None, receipt: Path) -> int:
    """A zero exit counts only with a receipt and a parsed Success outcome."""
    if returncode:
        return returncode
    outcome = result.get("outcome") if isinstance(result, dict) else None
    return 0 if returncode == 0 and receipt.exists() and isinstance(outcome, dict) and outcome.get("exitCode") == "Success" else 1


def verify_native_trx_report(directory: Path, published: dict, owner: dict, minimum_tests: int,
                             *, attached_run_id: str | None = None, attempt_id: str | None = None) -> None:
    terminal = published["terminal"]
    if terminal.get("outcome") != "passed" or terminal.get("cause") != "tests-completed":
        raise ValueError("package profile has no successful terminal native result")
    selected = [item for item in declared_diagnostics(published, owner, attached_run_id=attached_run_id, attempt_id=attempt_id)
                if item[0] == "native-report"]
    if len(selected) != 1:
        raise ValueError("package profile has no native test report")
    _, filename, maximum, digest = selected[0]
    held = open_directory(Path(directory.anchor), directory, create=False)
    try:
        body = read_private_artifact(held, filename, maximum)
    finally:
        os.close(held)
    markup = body.replace(b"\0", b"").upper()
    if hashlib.sha256(body).hexdigest() != digest or b"<!DOCTYPE" in markup or b"<!ENTITY" in markup:
        raise ValueError("native report does not match the declared safe content")
    document = ET.fromstring(body)  # nosec B314 -- authenticated private bytes and explicit markup restrictions above.
    namespace = {"trx": "http://microsoft.com/schemas/VisualStudio/TeamTest/2010"}
    summaries = document.findall("./trx:ResultSummary", namespace)
    counters = document.findall("./trx:ResultSummary/trx:Counters", namespace)
    rows = document.findall("./trx:Results/trx:UnitTestResult", namespace)
    ids = {row.get("testId") or row.get("testName") for row in rows}
    if (document.tag != f"{{{namespace['trx']}}}TestRun" or len(summaries) != 1
            or summaries[0].get("outcome") not in ("Passed", "Completed")
            or len(counters) != 1 or len(rows) < minimum_tests
            or len(ids) != len(rows) or any(not identity or not identity.strip() for identity in ids)
            or any(counters[0].get(key) != str(len(rows)) for key in ("total", "executed", "passed"))
            or counters[0].get("failed") != "0"
            or any(counters[0].get(key, "0") != "0" for key in ("error", "timeout", "aborted", "notExecuted"))
            or any(row.get("outcome") != "Passed" for row in rows)):
        raise ValueError("native report did not prove the required number of passing tests without skips")


def verify_clean_termination(termination: object, label: str) -> None:
    if not isinstance(termination, dict):
        raise ValueError(f"{label} termination metadata is malformed")
    if termination.get("leftoverWorkIds") != []:
        raise ValueError(f"{label} termination reported leftover work")
    if "failures" in termination and termination.get("failures") != []:
        raise ValueError(f"{label} termination reported failures")
    for key in ("ownedWork", "environmentAccess"):
        if key in termination:
            items = termination[key]
            if not isinstance(items, list) or any(not isinstance(item, dict) or item.get("status") == "failed" for item in items):
                raise ValueError(f"{label} termination reported failed {key}")


def verify_shared_owner_result(result: dict, receipt: Path, context: dict, profile: str, minimum_tests: int,
                               *, attached_profiles: list[str] | None = None,
                               attached_minimum_tests: dict[str, int] | None = None) -> None:
    """A tool exit alone cannot establish that the exact package owner and planned attached suites ran native tests."""
    owner = receipt_owner(receipt, context)
    directory = Path(owner["stateDirectory"]) / "diagnostics" / owner["runId"]
    path = directory / "test-result.json"
    if result.get("runId") != owner["runId"] or result.get("testResultPath") != str(path):
        raise ValueError("native result identity does not match the same-job owner receipt")
    recorded = read_json(read_owner_artifact(directory / "owner.json").decode("utf-8"))
    selection = recorded["selectedTest"]
    if (any(recorded.get(key) != owner[key] for key in ("runId", "attemptId", "environmentId", "executionContext"))
            or selection.get("name") != profile or selection.get("mode") != "package"
            or selection.get("executor") not in ("mtp", "vstest")):
        raise ValueError("durable owner does not match the requested package profile")
    published = read_json(read_owner_artifact(path).decode("utf-8"))
    validate_diagnostic_owner(published, owner)
    verify_native_trx_report(directory, published, owner, minimum_tests)
    if not attached_profiles:
        return
    attached_results = result.get("attachedResults")
    if not isinstance(attached_results, list) or len(attached_results) != len(attached_profiles):
        raise ValueError("attached native results do not match the planned attached profiles")
    attachments_doc = read_json(read_owner_artifact(directory / "attachments.json").decode("utf-8"))
    if (not isinstance(attachments_doc, dict) or attachments_doc.get("schema") != ATTACHMENTS_SCHEMA
            or attachments_doc.get("ownerRunId") != owner["runId"]
            or not isinstance(attachments_doc.get("attachments"), list)):
        raise ValueError("durable owner attachments cannot be verified")
    attachments = attachments_doc["attachments"]
    if len(attachments) != len(attached_profiles):
        raise ValueError("durable owner attachments count does not match planned attached profiles")
    durable_by_run: dict[str, dict] = {}
    for entry in attachments:
        if not isinstance(entry, dict):
            raise ValueError("durable owner attachment entry is malformed")
        entry_run_id = entry.get("attachedRunId")
        if (not isinstance(entry_run_id, str) or not IDENTITY.fullmatch(entry_run_id)
                or entry_run_id == owner["runId"] or entry_run_id in durable_by_run):
            raise ValueError("durable owner attachment has an invalid or duplicated run identity")
        durable_by_run[entry_run_id] = entry
    seen_runs = set()
    minimums = attached_minimum_tests or {}
    for expected_profile, item in zip(attached_profiles, attached_results):
        if not isinstance(item, dict) or item.get("profile") != expected_profile or item.get("status") != "completed":
            raise ValueError("attached result profile or status does not match the planned attached profile")
        outcome = item.get("outcome")
        if not isinstance(outcome, dict) or outcome.get("exitCode") != "Success":
            raise ValueError("attached result did not record a passing outcome")
        attached_run_id = item.get("runId")
        if (not isinstance(attached_run_id, str) or not IDENTITY.fullmatch(attached_run_id)
                or attached_run_id == owner["runId"] or attached_run_id in seen_runs):
            raise ValueError("attached result has an invalid or duplicated run identity")
        seen_runs.add(attached_run_id)
        attachment = item.get("attachment")
        durable = durable_by_run.get(attached_run_id)
        if not isinstance(attachment, dict) or not isinstance(durable, dict):
            raise ValueError("attached result lacks durable owner attachment metadata")
        execution = durable.get("execution")
        relayed_execution = attachment.get("execution")
        if (not isinstance(execution, dict) or not isinstance(relayed_execution, dict)
                or durable.get("ownerRunId") != owner["runId"]
                or durable.get("environmentId") != owner["environmentId"]
                or attachment.get("ownerRunId") != owner["runId"]
                or attachment.get("environmentId") != owner["environmentId"]
                or attachment.get("attachedRunId") != attached_run_id
                or attachment.get("outcome") != "passed"
                or durable.get("outcome") != "passed"
                or durable.get("endReason") != "terminal-outcome"
                or execution.get("profile") != expected_profile or execution.get("mode") != "package"
                or relayed_execution.get("profile") != expected_profile or relayed_execution.get("mode") != "package"):
            raise ValueError("durable attachment metadata does not match the planned attached profile")
        attempt_id = execution.get("attemptId")
        if (not isinstance(attempt_id, str) or not IDENTITY.fullmatch(attempt_id)
                or attempt_id == owner["attemptId"]
                or relayed_execution.get("attemptId") != attempt_id):
            raise ValueError("durable attachment metadata has an invalid or mismatched attempt identity")
        if durable.get("termination") is not None:
            verify_clean_termination(durable["termination"], "durable attachment")
        if attachment.get("termination") is not None:
            verify_clean_termination(attachment["termination"], "relayed attachment")
        attached_dir = Path(owner["stateDirectory"]) / "diagnostics" / attached_run_id
        attached_path = attached_dir / "test-result.json"
        if item.get("testResultPath") != str(attached_path):
            raise ValueError("attached result path does not match the durable attached diagnostics")
        attached_published = read_json(read_owner_artifact(attached_path).decode("utf-8"))
        validate_diagnostic_attached(attached_published, owner, attached_run_id, attempt_id)
        published_termination = attached_published.get("termination")
        if isinstance(published_termination, dict) and published_termination.get("state") == "populated":
            verify_clean_termination(published_termination, "published attached result")
        verify_native_trx_report(attached_dir, attached_published, owner, minimums.get(expected_profile, 1),
                                 attached_run_id=attached_run_id, attempt_id=attempt_id)


class ToolSession:
    """One gated tool session: records it before launch, signals only the tool's own processes, bounds every stop."""

    def __init__(self):
        """Start with no tool process, no observed signal and nothing released or sent."""
        self.child = None
        self.process = None
        self.signals = []
        self.released = False
        self.interrupted = False
        self.terminated = False

    def signal_tool(self, number: int) -> None:
        """Signal the gated muxer and the tool it runs, never the composed processes the tool started."""
        signal_processes(tool_processes(self.process), self.process["session"], number)

    def handle(self, signum, frame):
        """Record one runner signal and forward it at once."""
        self.signals.append({"signal": signum, "observedAt": time.monotonic()})
        self.forward()

    def forward(self) -> None:
        """Deliver the runner's cancellation to the released tool only, escalating to SIGTERM on a second signal."""
        if self.child is None or not self.released or self.child.poll() is not None:
            return
        if self.signals and not self.interrupted:
            self.interrupted = True
            self.signal_tool(signal.SIGINT)
        if len(self.signals) > 1:
            self.terminate()

    def terminate(self) -> None:
        """Send SIGTERM to the tool once."""
        if not self.terminated:
            self.terminated = True
            self.signal_tool(signal.SIGTERM)

    def launch(self, command: list[str], root: Path, receipt: Path, context: dict, output, errors) -> None:
        """Start the gate in a new session and release the tool only after its job-bound record is durable."""
        self.child = subprocess.Popen(
            GATE + command,  # nosec B603 # nosemgrep -- fixed gate and tool/verb; checked, equals-bound option values only.
            cwd=root,
            stdin=subprocess.PIPE,
            stdout=output,
            stderr=errors,
            start_new_session=True,
        )
        try:
            self.process = write_process_record(receipt, context, self.child.pid)
            if not self.signals:
                self.child.stdin.write(b"1\n")
                self.child.stdin.flush()
                self.released = True
        finally:
            self.child.stdin.close()

    def cancellation_settled(self) -> bool:
        """Escalate on the tool inside the runner grace; return once the final kill was sent."""
        # Composed processes are never signalled here: the always() finalizer's exact down withdraws attachments before
        # it stops whatever the tool left behind. The tool handles only SIGINT cooperatively, so this SIGTERM and the
        # final kill end a tool that has not recorded withdrawal within that time, and a CI AppHost then stops on losing
        # stdin before the exact down; the runner's own process-tree kill after its grace can do the same.
        self.forward()
        elapsed = time.monotonic() - self.signals[0]["observedAt"]
        if elapsed >= CANCELLATION_FINAL_SECONDS:
            if self.released:
                self.signal_tool(signal.SIGKILL)
            wait_for_child(self.child, 0.5)
            return True
        if elapsed >= CANCELLATION_ESCALATION_SECONDS:
            self.terminate()
        return False

    def wait(self, timeout: int) -> bool:
        """Wait for the tool; return True only when the helper's own timeout expired."""
        deadline = time.monotonic() + timeout
        while not wait_for_child(self.child, 0.1):
            if self.signals:
                if self.cancellation_settled():
                    return False
            elif time.monotonic() >= deadline:
                return True
        return False

    def stop_after_timeout(self) -> None:
        """A timeout is not a job cancellation: interrupt the tool, which withdraws before it stops anything, then kill it."""
        # The tool handles only SIGINT cooperatively; SIGTERM would end it before withdrawal. The tool records this
        # interrupt as owner cancellation (holds end as ci-job-cancelled); execution.json and exit 124 classify the timeout.
        # A tool that has not recorded withdrawal within TIMEOUT_STOP_SECONDS is killed before it.
        self.signal_tool(signal.SIGINT)
        if not wait_for_child(self.child, TIMEOUT_STOP_SECONDS):
            self.signal_tool(signal.SIGKILL)
            wait_for_child(self.child, POST_KILL_WAIT_SECONDS)

    def record(self, evidence: Path, context: dict, timed_out: bool, output, errors):
        """Write execution evidence before parsing the tool output, then complete it with the parsed result."""
        observed = {"schema": EXECUTION_SCHEMA, "executionContext": context, "processExitCode": self.child.poll(),
                    "launched": self.released, "cancelled": bool(self.signals), "timedOut": timed_out,
                    "signals": [item["signal"] for item in self.signals], "outputParsed": False, "result": None,
                    "stderr": stderr_record(bounded_output(errors))}
        write_evidence(evidence, "execution.json", observed)
        result = parsed_output(bounded_output(output))
        write_evidence(evidence, "execution.json", {**observed, "outputParsed": result is not None, "result": result})
        return result


def execute_integration(command: list[str], root: Path, receipt: Path, evidence: Path, timeout: int,
                        context: dict | None = None, *, shared_profile: str | None = None, minimum_tests: int = 1,
                        attached_profiles: list[str] | None = None,
                        attached_minimum_tests: dict[str, int] | None = None,
                        attached_evidence: dict[str, Path] | None = None) -> int:
    """Run the tool in its own recorded session; cancellation stays inside the runner grace, timeouts finalize here."""
    context = context or ci_context()
    session = ToolSession()
    previous = {sig: signal.signal(sig, session.handle) for sig in (signal.SIGINT, signal.SIGTERM)}
    temporary = job_root("RUNNER_TEMP")
    try:
        with tempfile.TemporaryFile(dir=temporary) as output, tempfile.TemporaryFile(dir=temporary) as errors:
            session.launch(command, root, receipt, context, output, errors)
            timed_out = session.wait(timeout)
            if timed_out:
                session.stop_after_timeout()
            result = session.record(evidence, context, timed_out, output, errors)
        if session.signals:
            # Exact down after cancellation belongs to the always() finalizer; nothing here outlasts the runner grace.
            return 130
        cleanup = finalize(root, receipt, evidence, job_status="", attached_evidence=attached_evidence)
        if timed_out:
            return 124
        outcome = execution_outcome(session.child.returncode, result, receipt) or cleanup
        if outcome == 0 and shared_profile is not None:
            try:
                verify_shared_owner_result(result, receipt, context, shared_profile, minimum_tests,
                                           attached_profiles=attached_profiles,
                                           attached_minimum_tests=attached_minimum_tests)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, ET.ParseError) as error:
                print(f"run-module-integration: native owner result refused ({type(error).__name__})", file=sys.stderr)
                return 1
        return outcome
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def qualification_owners(owners: list[str]) -> list[str]:
    """Canonicalize the explicit additive reference-owner set before any effects."""
    if len(owners) > 3 or len(set(owners)) != len(owners) or any(
        owner not in {"eventstore", "tenants", "memories"} for owner in owners
    ):
        raise ValueError("qualification owners must be unique supported reference identities")
    return sorted(owners)


def run_integration(
    root: Path, manifest: str, profiles: list[str], receipt: Path, evidence: Path, timeout: int = DEFAULT_TIMEOUT_SECONDS,
    owners: list[str] | None = None, *, prepared_native_build: bool = False, minimum_tests: int = 1,
    attached_profiles: list[str] | None = None,
    attached_minimum_tests: dict[str, int] | None = None,
    attached_evidence: dict[str, Path] | None = None,
) -> int:
    owners = qualification_owners(owners or [])
    attached = list(attached_profiles or [])
    if (not isinstance(timeout, int) or isinstance(timeout, bool)
            or not MINIMUM_TIMEOUT_SECONDS <= timeout <= MAXIMUM_TIMEOUT_SECONDS):
        raise ValueError("integration timeout must be a whole number of seconds from 60 to 86400")
    context = ci_context()
    root, receipt, evidence = checked_paths(root, receipt, evidence)
    if not profiles:
        raise ValueError("integration requires at least one owner profile")
    if attached and owners:
        raise ValueError("attached profiles cannot be combined with qualification owners")
    if attached and (len(set(attached)) != len(attached) or set(attached) & set(profiles)):
        raise ValueError("attached profiles must be unique and distinct from owner profiles")
    manifest_path = selected_manifest(root, manifest, profiles + attached)
    if prepared_native_build and (len(profiles) != 1 or type(minimum_tests) is not int or minimum_tests < 1):
        raise ValueError("shared runner-owned integration requires one native package suite and a positive test minimum")
    checked_attached_minimums: dict[str, int] | None = None
    if attached_minimum_tests is not None:
        if not prepared_native_build:
            raise ValueError("attached test minimums require prepared_native_build")
        if not isinstance(attached_minimum_tests, dict) or set(attached_minimum_tests) - set(attached):
            raise ValueError("attached test minimums must apply only to planned attached profiles")
        for value in attached_minimum_tests.values():
            if type(value) is not int or value < 1:
                raise ValueError("attached test minimums must be positive integers")
        checked_attached_minimums = dict(attached_minimum_tests)
    checked_attached_evidence: dict[str, Path] | None = None
    if attached_evidence is not None:
        if not isinstance(attached_evidence, dict) or set(attached_evidence) - set(attached):
            raise ValueError("attached evidence destinations must apply only to planned attached profiles")
        workspace = job_root("GITHUB_WORKSPACE")
        checked_attached_evidence = {}
        seen_destinations: set[Path] = {evidence}
        for name, destination in attached_evidence.items():
            bounded = bounded_path(destination, workspace)
            if not bounded.is_relative_to(workspace / "TestResults"):
                raise ValueError("attached evidence must stay under workspace/TestResults")
            if bounded in seen_destinations:
                raise ValueError("attached evidence destinations must be distinct from owner and sibling evidence")
            seen_destinations.add(bounded)
            checked_attached_evidence[name] = bounded
    native_arguments = prepared_release_arguments() if prepared_native_build else []
    verify_tool(root)
    verify_preparation()
    if receipt.exists() or receipt.is_symlink() or process_record_path(receipt).exists() or process_record_path(receipt).is_symlink():
        raise ValueError("each CI integration invocation requires a fresh owner receipt")
    held = open_directory(job_root("RUNNER_TEMP"), receipt.parent)
    os.close(held)
    write_evidence(
        evidence,
        "invocation.json",
        {"executionContext": context, "profiles": profiles, "classification": "baseline-only", "timeoutSeconds": timeout,
         **({"attachedProfiles": attached} if attached else {}),
         **({"qualificationOwners": owners} if owners else {})},
    )
    command = TOOL + [
        "test",
        "--manifest=" + str(manifest_path),
        "--mode=package",
        "--ci-owner-receipt=" + str(receipt),
        "--output=json",
    ]
    command += ["--profile=" + profile for profile in profiles]
    command += ["--attach-profile=" + name for name in attached]
    command += ["--with-owner=" + owner for owner in owners]
    if prepared_native_build:
        return execute_integration(command + native_arguments, root, receipt, evidence, timeout, context,
                                   shared_profile=profiles[0], minimum_tests=minimum_tests,
                                   attached_profiles=attached or None,
                                   attached_minimum_tests=checked_attached_minimums,
                                   attached_evidence=checked_attached_evidence)
    return execute_integration(command, root, receipt, evidence, timeout, context,
                               attached_evidence=checked_attached_evidence)


def derived_timeout(step_minutes: int, job_minutes: int, job_started: int, now: float | None = None) -> int:
    """Fit the helper timeout and every bounded wait after it inside the step and the job's actual remaining time."""
    values = (step_minutes, job_minutes, job_started)
    if any(not isinstance(value, int) or isinstance(value, bool) or value <= 0 for value in values):
        raise ValueError("integration budget inputs must be positive whole numbers")
    now = time.time() if now is None else now
    if not 0 <= now - job_started <= job_minutes * 60:
        raise ValueError("the recorded job start is not within this job's timeout")
    step = step_minutes * 60 - STEP_RESERVE_SECONDS
    job = job_started - JOB_SETUP_ALLOWANCE_SECONDS + job_minutes * 60 - now - STEP_RESERVE_SECONDS - FINALIZER_STEP_SECONDS
    timeout = int(min(step, job, MAXIMUM_TIMEOUT_SECONDS))
    if timeout < MINIMUM_TIMEOUT_SECONDS:
        raise ValueError("the job's remaining time cannot hold the minimum integration timeout and its exact cleanup")
    return timeout


def integration_timeout(args) -> int:
    """Use the explicit timeout, or derive it from the step and job budgets; never both."""
    budget = (args.step_timeout_minutes, args.job_timeout_minutes, args.job_started_epoch)
    if all(value is None for value in budget):
        return DEFAULT_TIMEOUT_SECONDS if args.timeout_seconds is None else args.timeout_seconds
    if args.timeout_seconds is not None or any(value is None for value in budget):
        raise ValueError("derive the integration timeout from all of the step and job budget inputs, or pass it alone")
    return derived_timeout(*budget)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("run", "finalize"))
    parser.add_argument("--job-status", choices=("", "success", "failure", "cancelled"), default="")
    parser.add_argument("--manifest", default="")
    parser.add_argument("--profiles", default="")
    parser.add_argument("--owners", default="")
    parser.add_argument("--timeout-seconds", type=int, default=None)
    parser.add_argument("--step-timeout-minutes", type=int, default=None)
    parser.add_argument("--job-timeout-minutes", type=int, default=None)
    parser.add_argument("--job-started-epoch", type=int, default=None)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.operation == "finalize":
            if args.owners:
                raise ValueError("qualification owners apply only to a fresh test invocation")
            if any(value is not None for value in (args.timeout_seconds, args.step_timeout_minutes,
                                                   args.job_timeout_minutes, args.job_started_epoch)):
                raise ValueError("the integration timeout applies only to a fresh test invocation")
            return finalize(Path.cwd(), args.receipt, args.evidence, job_status=args.job_status)
        timeout = integration_timeout(args)
        return run_integration(Path.cwd(), args.manifest, args.profiles.split(), args.receipt, args.evidence,
                               timeout=timeout, owners=args.owners.split())
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, subprocess.SubprocessError) as error:
        print(f"run-module-integration: {type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
