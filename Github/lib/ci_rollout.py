"""Private hosted CI rollout inputs. Preparation never creates or deletes a cluster."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import tempfile

from ci_config import _read_json, validate_rollout
from ci_pipeline import PipelineError, publish_outputs

TOOLS = Path(__file__).resolve().with_name("rollout-tools.json")
SOURCE = re.compile(r"[a-f0-9]{40}")
REPO = re.compile(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+")
PLATFORM = "{{json .}}"
STATE = "HEXALITH_PREPARED_INPUTS_RECEIPT"
DAPR_CLI_SHA = "HEXALITH_STANDALONE_DAPR_CLI_SHA256"


def hosted_linux() -> None:
    if (platform.system() != "Linux" or platform.machine() not in ("x86_64", "AMD64")
            or os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"):
        raise PipelineError("rollout, prepared OCI and Debug/source require hosted Linux x64")


def job_directory(workspace: Path) -> Path:
    raw = os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()
    directory = Path(raw)
    if (not directory.is_absolute() or directory.resolve() != directory or not directory.is_dir()
            or directory.is_relative_to(workspace.resolve()) or any(ord(char) < 32 for char in raw)):
        raise PipelineError("prepared inputs require a real private directory outside the source checkout")
    return directory


def identity(workspace: Path) -> dict:
    from ci_debug_source import revision
    sha = revision(workspace)
    variables = [os.environ.get(name, "") for name in
                 ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_JOB", "GITHUB_REPOSITORY")]
    run, attempt, job, repository = variables
    if (sha != os.environ.get("GITHUB_SHA") or not SOURCE.fullmatch(sha)
            or not re.fullmatch(r"[1-9][0-9]*", run) or not re.fullmatch(r"[1-9][0-9]*", attempt)
            or not re.fullmatch(r"[a-zA-Z0-9_-]+", job) or not REPO.fullmatch(repository)):
        raise PipelineError("prepared inputs require the exact hosted source, repository, run, attempt and job")
    return {"source": sha, "repository": repository, "run": run, "attempt": attempt, "job": job}


def file_digest(path: Path) -> str:
    try:
        info = path.lstat()
        if path.resolve() != path or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("not a private regular file")
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError as error:
        raise PipelineError(f"invalid prepared input file: {path.name}") from error


def native(root: Path, arguments: list[str], seconds: int = 20) -> str:
    from ci_environment import native_command
    return native_command(arguments, root, seconds, capture=True).strip()


def require_native_tools(root: Path) -> None:
    if not native(root, ["docker", "version", "--format", "{{.Server.Version}}"]):
        raise PipelineError("rollout requires Docker server access")
    version = native(root, ["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
                            "$PSVersionTable.PSVersion.ToString()"])
    match = re.fullmatch(r"([0-9]+)\.([0-9]+)\.[0-9]+", version)
    if match is None or tuple(map(int, match.groups())) < (7, 5):
        raise PipelineError("rollout requires stable PowerShell >= 7.5")
    if not native(root, ["curl", "--version"]).startswith("curl "):
        raise PipelineError("rollout requires curl")
    if not native(root, ["openssl", "version"]).startswith("OpenSSL "):
        raise PipelineError("rollout requires OpenSSL")


def canonical_docker_digest(reference: str) -> str:
    """Normalize Docker's familiar Hub names without accepting a different repository."""
    name, digest = reference.rsplit("@", 1)
    prefix, _, final = name.rpartition("/")
    repo = "/".join(part for part in (prefix, final.partition(":")[0]) if part)
    first, separator, remainder = repo.partition("/")
    if not separator or (first != "localhost" and "." not in first and ":" not in first):
        remainder = repo
        first = "docker.io"
    if first in ("docker.io", "index.docker.io"):
        first = "docker.io"
        if "/" not in remainder:
            remainder = "library/" + remainder
    return f"{first}/{remainder}@{digest}"


def docker_image(root: Path, reference: str) -> dict:
    try:
        value = json.loads(native(root, ["docker", "image", "inspect", "--format", PLATFORM, reference]))
        image_id = value["Id"]
        digests = value["RepoDigests"]
        if (value["Os"] != "linux" or value["Architecture"] != "amd64"
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id)
                or not isinstance(digests, list)
                or canonical_docker_digest(reference) not in {canonical_docker_digest(item) for item in digests}):
            raise ValueError("unexpected image identity")
        return {"id": image_id, "platform": "linux/amd64"}
    except (AttributeError, ValueError, KeyError, TypeError) as error:
        raise PipelineError(f"rollout image identity mismatch: {reference}") from error


def build_rollout(root: Path, settings: dict, directory: Path, *, shared_dapr: bool) -> dict:
    from ci_environment import DAPR_RECEIPT_ENV, dapr_job_identity, dapr_versions, download_dapr_cli
    from qualification_tools import read_manifest, stage

    require_native_tools(root)
    manifest = read_manifest(TOOLS.parent, TOOLS.name)
    results = stage(TOOLS.parent, TOOLS.name, temporary=directory)
    tools_directory = Path(results["directory"])
    tools = {}
    for item in manifest:
        name = item["name"]
        path = tools_directory / name
        digest = file_digest(path)
        if digest != item["sha256"]:
            raise PipelineError(f"installed rollout tool mismatch: {name}")
        version = item["url"].split("/v", 1)[1].split("/", 1)[0]
        if name == "kind":
            if not native(root, [str(path), "version"]).startswith(f"kind v{version} "):
                raise PipelineError("kind reported a different version")
        elif json.loads(native(root, [str(path), "version", "--client", "-o", "json"]))["clientVersion"]["gitVersion"] != f"v{version}":
            raise PipelineError("kubectl reported a different version")
        tools[name] = {"path": path.relative_to(directory).as_posix(), "sha256": digest}
    runtime, cli = dapr_versions()
    if shared_dapr:
        # Standalone setup already authenticated this CLI. Copy only its same-job
        # exact worker binary into the rollout handoff; do not initialize twice.
        available = shutil.which("dapr")
        original = Path(available) if available else None
        receipt_path = Path(os.environ.get(DAPR_RECEIPT_ENV, ""))
        if (original is None or original.parent.parent != directory.parent
                or not original.parent.name.startswith("hexalith-ci-dapr-")
                or receipt_path.parent != directory.parent or receipt_path.resolve() != receipt_path):
            raise PipelineError("rollout cannot reuse an unproven standalone Dapr CLI")
        receipt = _read_json(receipt_path)
        if (receipt.get("status") != "complete" or receipt.get("identity") != dapr_job_identity()
                or receipt.get("runtimeVersion") != runtime
                or os.environ.get(DAPR_CLI_SHA) != file_digest(original)):
            raise PipelineError("Dapr CLI differs from the verified standalone setup")
        binary = tools_directory / "dapr"
        shutil.copyfile(original, binary)
        binary.chmod(0o500)
    else:
        binary, installed = download_dapr_cli(tools_directory)
        if installed != runtime:
            raise PipelineError("Dapr catalog runtime identity changed")
        binary.chmod(0o500)
    if f"CLI version: {cli}" not in [line.strip() for line in native(root, [str(binary), "--version"]).splitlines()]:
        raise PipelineError("Dapr CLI reported a different version")
    tools["dapr"] = {"path": binary.relative_to(directory).as_posix(), "sha256": file_digest(binary)}
    images = {}
    for reference in (settings["nodeImage"], settings["sqlImage"], *settings["runtimeImages"]):
        native(root, ["docker", "pull", "--platform=linux/amd64", reference], 240)
        images[reference] = docker_image(root, reference)
    return {"tools": tools, "images": images, "settings": settings}


def prepare(prepared, rollout: dict | None, oci: list | None) -> None:
    if not rollout and not oci:
        return
    hosted_linux()
    identity_before = identity(prepared.workspace)
    if os.environ.get(STATE):
        raise PipelineError("prepared rollout and OCI inputs may only be produced once per job")
    directory = Path(tempfile.mkdtemp(prefix="hexalith-prepared-inputs-", dir=job_directory(prepared.workspace)))
    try:
        from ci_prepared_oci import build_archives
        rollout_result = build_rollout(prepared.root, validate_rollout(rollout), directory,
                                       shared_dapr=prepared.document["dapr"]) if rollout else None
        archives = build_archives(prepared, oci, identity_before, directory) if oci else {}
        receipt = directory / "receipt.json"
        receipt.write_text(json.dumps({"schema": "hexalith.prepared-inputs.v1", "identity": identity_before,
                                       "rollout": rollout_result, "oci": archives}, sort_keys=True) + "\n",
                           encoding="utf-8")
        receipt.chmod(0o400)
        digest = file_digest(receipt)
        verify(prepared.workspace, prepared.root, receipt, digest)
        publish_outputs({"receipt": str(receipt), "receipt-sha256": digest})
    except BaseException:
        shutil.rmtree(directory)
        raise


def verify(workspace: Path, root: Path, receipt: Path, digest: str) -> dict:
    """Compare the independently transferred receipt, file and local image identities."""
    hosted_linux()
    base = job_directory(workspace)
    directory = receipt.parent
    if (directory.parent != base or not directory.name.startswith("hexalith-prepared-inputs-")
            or receipt.name != "receipt.json" or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or file_digest(receipt) != digest):
        raise PipelineError("prepared inputs receipt digest or path mismatch")
    data = _read_json(receipt)
    if (not isinstance(data, dict) or set(data) != {"schema", "identity", "rollout", "oci"}
            or data["schema"] != "hexalith.prepared-inputs.v1" or data["identity"] != identity(workspace)):
        raise PipelineError("prepared inputs receipt source or job mismatch")
    rollout = data["rollout"]
    if rollout:
        from qualification_tools import read_manifest
        pins = {item["name"]: item["sha256"] for item in read_manifest(TOOLS.parent, TOOLS.name)}
        if (set(rollout["tools"]) != pins.keys() | {"dapr"}
                or any(rollout["tools"][name]["sha256"] != digest for name, digest in pins.items())):
            raise PipelineError("rollout tool inventory differs from the shared pins")
        if any(docker_image(root, reference) != image for reference, image in rollout["images"].items()):
            raise PipelineError("prepared rollout image changed")
    files = [entry for archive in data["oci"].values() for entry in archive["files"].values()]
    files.extend(rollout["tools"].values() if rollout else ())
    for entry in files:
        path = directory / entry["path"]
        if not path.is_relative_to(directory) or file_digest(path) != entry["sha256"]:
            raise PipelineError(f"prepared input changed: {path.name}")
    return data


def export(workspace: Path, root: Path, receipt: Path, digest: str) -> None:
    from ci_environment import export_path
    data = verify(workspace, root, receipt, digest)
    directory = receipt.parent
    result = {}
    if data["rollout"]:
        rollout = data["rollout"]
        export_path((directory / rollout["tools"]["kind"]["path"]).parent)
        result["HEXALITH_ROLLOUT_IMAGES"] = json.dumps(rollout["settings"], separators=(",", ":"))
    if data["oci"]:
        result["HEXALITH_PREPARED_OCI"] = json.dumps({
            name: {**{key: str(directory / entry["path"]) for key, entry in archive["files"].items()},
                   "image": archive["image"], "platforms": archive["platforms"]}
            for name, archive in data["oci"].items()}, separators=(",", ":"))
    result[STATE] = str(receipt)
    result["HEXALITH_PREPARED_INPUTS_RECEIPT_SHA256"] = digest
    target = os.environ.get("GITHUB_ENV")
    if not target:
        raise PipelineError("prepared inputs require the hosted job environment export")
    with Path(target).open("a", encoding="utf-8") as stream:
        for key, value in result.items():
            stream.write(f"{key}={value}\n")
