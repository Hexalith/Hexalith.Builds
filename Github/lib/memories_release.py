"""Closed companion and recovery contract for the Memories release only."""
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request
import zipfile

from release_draft import (CONTAINER_NAME, DIGEST, MAX_MANIFEST, PACKAGE_ID,
                           artifact_inventory, artifact_metadata, bounded, limited_read, MAX_ARCHIVE, strict_json)
from release_state import ReleaseError, SHA, STABLE

REPOSITORY = "Hexalith/Hexalith.Memories"
PRODUCTION_WORKFLOW = ".github/workflows/release.yml"
REHEARSAL_WORKFLOW = ".github/workflows/release-handoff-rehearsal.yml"
RECOVERY_WORKFLOW = ".github/workflows/recover-partial-release.yml"
DEPLOYMENT = "hexalith-memories-production.yaml"
RECEIPT = "memories-release-failure.json"
REGISTRY = "registry.hexalith.com"
PLATFORMS = ["linux/amd64", "linux/arm64"]
HOSTED = {"ServerImage": "memories", "McpImage": "memories-mcp",
          "AccessTelemetryImage": "memories-access-telemetry",
          "AccessTelemetryClockImage": "memories-access-telemetry-clock"}
IMAGES = {*HOSTED.values(), "memories-domain-service"}
PAIR_KEYS = ("artifact-run", "artifact-attempt", "artifact-id", "artifact-digest",
             "companion-id", "companion-digest")
# Full render pins, not an image-line heuristic. Produced by the frozen renderer
# with v1.36.1 kubectl on Linux from git archive with checkout attributes applied.
# Changes to the production overlay or renderer require an independently reviewed pin.
RENDER_INPUTS = {"deploy/kubernetes": "d14d05f7f80b9ab63183da63ff021bee930de2ff",
                 "tools/render-production-deployment.ps1": "f2afd27900ee5bde10ce0b954feace99ce66d927"}
RENDER_SHA256 = "6a8cede0f438b79de863057f585171cec51e1ed8f003a82b4dd92ac3543b2c65"


def require_memories(repository):
    if repository != REPOSITORY:
        raise ReleaseError("Memories companion contract is repository-scoped")


def positive(value):
    if not isinstance(value, str) or re.fullmatch(r"[1-9][0-9]{0,18}", value) is None:
        raise ReleaseError("invalid Memories release numeric identity")
    return int(value)


def digest_of(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def pinned_inputs(git, sha):
    """Use Git objects, never checkout code, on the protected reader."""
    if SHA.fullmatch(sha) is None:
        raise ReleaseError("invalid Memories release source")
    for path, digest in RENDER_INPUTS.items():
        if git.run("rev-parse", "--verify", sha + ":" + path).stdout.strip() != digest.encode():
            raise ReleaseError("Memories production render inputs are not pinned")
    def inventory(path, field, key, size, pattern):
        doc = strict_json(git.blob(sha, path))
        rows = doc.get(field) if isinstance(doc, dict) else None
        if not isinstance(rows, list) or len(rows) != size:
            raise ReleaseError("invalid pinned Memories release inventory")
        rows_by_id = {}
        for row in rows:
            if not isinstance(row, dict):
                raise ReleaseError("invalid pinned Memories release inventory row")
            identity, project = row.get(key), row.get("project")
            if (not isinstance(identity, str) or not pattern.fullmatch(identity) or identity in rows_by_id
                    or not isinstance(project, str) or not re.fullmatch(r"src/[\w.-]+/[\w.-]+\.csproj", project)):
                raise ReleaseError("invalid or duplicate pinned Memories release identity")
            rows_by_id[identity] = project
        if len(set(rows_by_id.values())) != size or len({key.casefold() for key in rows_by_id}) != size:
            raise ReleaseError("duplicate pinned Memories release project or identity")
        return doc, rows_by_id
    _, packages = inventory("tools/release-packages.json", "packages", "id", 10, PACKAGE_ID)
    document, containers = inventory("tools/release-containers.json", "images", "repository", 5, CONTAINER_NAME)
    if (document.get("schemaVersion") != "hexalith.memories.container-publication.v1"
            or document.get("platforms") != PLATFORMS or set(containers) != IMAGES
            or any(not name.startswith("Hexalith.Memories.") for name in packages)):
        raise ReleaseError("pinned Memories release inventory does not match the admitted profile")
    return packages, containers


def image_arguments(version):
    if not STABLE.fullmatch("v" + version):
        raise ReleaseError("invalid Memories release version")
    return {parameter: f"{REGISTRY}/{name}:{version}" for parameter, name in HOSTED.items()}


def verify_deployment(data, version):
    normalized = data
    for parameter, image in image_arguments(version).items():
        reference = f"image: {image}\n".encode()
        if normalized.count(reference) != 1:
            raise ReleaseError("Memories deployment image references do not match the release inventory")
        placeholder = f"image: {REGISTRY}/{HOSTED[parameter]}:0.0.0\n".encode()
        normalized = normalized.replace(reference, placeholder, 1)
    if hashlib.sha256(normalized).hexdigest() != RENDER_SHA256:
        raise ReleaseError("Memories deployment differs from the exact pinned production render")


def single_member(payload, *, name, digest):
    """Never extract the archive to a filesystem, including on failure."""
    if len(payload) > 2 * MAX_MANIFEST or digest_of(payload) != digest:
        raise ReleaseError("Memories companion or receipt raw digest mismatch")
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            entries = archive.infolist()
            if (len(entries) != 1 or entries[0].orig_filename != name
                    or (entries[0].external_attr >> 16) & 0o170000 not in (0, 0o100000)
                    or not 1 <= entries[0].file_size <= MAX_MANIFEST):
                raise ReleaseError("invalid Memories companion or receipt member")
            return archive.read(entries[0])
    except (zipfile.BadZipFile, RuntimeError, OSError, NotImplementedError, ValueError) as error:
        if isinstance(error, ReleaseError):
            raise
        raise ReleaseError("invalid Memories companion or receipt ZIP") from error


def identity(values):
    keys = ("sha", "version", *PAIR_KEYS)
    result = {key: values.get(key, "") for key in keys}
    if (any(not isinstance(value, str) for value in result.values())
            or not SHA.fullmatch(result["sha"]) or not STABLE.fullmatch("v" + result["version"])):
        raise ReleaseError("invalid Memories release source/version identity")
    for key in ("artifact-run", "artifact-attempt", "artifact-id", "companion-id"):
        positive(result[key])
    if (result["artifact-id"] == result["companion-id"]
            or not all(DIGEST.fullmatch(result[key]) for key in ("artifact-digest", "companion-digest"))):
        raise ReleaseError("invalid Memories release artifact pair")
    return result


def artifact_names(attempt):
    positive(attempt)
    return ("release-attempt-" + attempt, "memories-production-attempt-" + attempt,
            "memories-failure-receipt-attempt-" + attempt)


def timestamp(text):
    if not isinstance(text, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", text):
        raise ReleaseError("invalid Memories producer timestamp")
    try:
        return datetime.fromisoformat(text)
    except ValueError as error:
        raise ReleaseError("invalid Memories producer timestamp") from error


def producer(api, values, workflow, *, recovery, now):
    if workflow not in {PRODUCTION_WORKFLOW, REHEARSAL_WORKFLOW}:
        raise ReleaseError("unexpected Memories release producer workflow")
    root = "/repos/" + api.repository
    def get(path):
        response = api.get(root + path, deadline=api.clock() + 120)
        if not isinstance(response, dict):
            raise ReleaseError("invalid Memories producer metadata")
        return response
    repository = get("")
    repository_id = repository.get("id")
    workflow_id = get("/actions/workflows/" + workflow.rsplit("/", 1)[1]).get("id")
    run = get(f"/actions/runs/{values['artifact-run']}/attempts/{values['artifact-attempt']}")
    def same_repository(data):
        return (isinstance(data, dict) and type(data.get("id")) is int
                and data["id"] == repository_id and data.get("full_name") == REPOSITORY)
    if (type(repository_id) is not int or repository_id < 1 or not same_repository(repository)
            or type(workflow_id) is not int or workflow_id < 1
            or type(run.get("workflow_id")) is not int or run["workflow_id"] != workflow_id
            or type(run.get("id")) is not int or run["id"] != positive(values["artifact-run"])
            or type(run.get("run_attempt")) is not int or run["run_attempt"] != positive(values["artifact-attempt"])
            or run.get("path") != workflow or run.get("event") != "workflow_dispatch"
            or run.get("head_branch") != "main" or run.get("head_sha") != values["sha"]
            or not same_repository(run.get("repository")) or not same_repository(run.get("head_repository"))):
        raise ReleaseError("Memories producer repository/workflow/run/attempt/source mismatch")
    if recovery:
        if run.get("status") != "completed" or run.get("conclusion") != "failure":
            raise ReleaseError("Memories recovery requires a completed failed producer attempt")
    elif run.get("status") != "in_progress" or run.get("conclusion") is not None:
        raise ReleaseError("Memories producer attempt is not in progress")
    start = timestamp(run.get("run_started_at"))
    end = timestamp(run.get("updated_at")) if recovery else now
    if not start <= end <= now:
        raise ReleaseError("invalid Memories producer attempt time window")
    return repository_id, start, end


def receipt_bytes(values, workflow):
    return (json.dumps({"schema": "hexalith.memories.release-failure.v1", "repository": REPOSITORY,
                        "producer-workflow": workflow, **identity(values)}, sort_keys=True) + "\n").encode()


def verify_pair(git, api, values, *, workflow, run_id, run_attempt, receipt=None, files=None,
                now=None, package_paths=None, package_policies=None):
    """Authenticate the entire pair (and failure receipt) before exposing any file."""
    require_memories(api.repository)
    pair = identity(values)
    if receipt is None and (pair["artifact-run"], pair["artifact-attempt"]) != (run_id, run_attempt):
        raise ReleaseError("Memories handoff must use this producer run and attempt")
    now = now or datetime.now(timezone.utc)
    repository_id, start, end = producer(api, pair, workflow, recovery=receipt is not None, now=now)
    names = artifact_names(pair["artifact-attempt"])
    bindings = [(pair["artifact-id"], pair["artifact-digest"], names[0]),
                (pair["companion-id"], pair["companion-digest"], names[1])]
    if receipt is not None:
        receipt_id, receipt_digest = receipt
        if (receipt_id in (pair["artifact-id"], pair["companion-id"])
                or not isinstance(receipt_digest, str) or not DIGEST.fullmatch(receipt_digest)):
            raise ReleaseError("invalid independent Memories failure receipt identity")
        bindings.append((receipt_id, receipt_digest, names[2]))
    for token, digest, name in bindings:
        artifact_id = positive(token)
        data = api.get(f"/repos/{api.repository}/actions/artifacts/{artifact_id}", deadline=api.clock() + 120)
        artifact_metadata(data, artifact_id=artifact_id, run_id=positive(pair["artifact-run"]),
                          digest=digest, sha=pair["sha"], now=now, name=name)
        run = data["workflow_run"]
        if (any(type(run.get(field)) is not int or run[field] != repository_id
                for field in ("repository_id", "head_repository_id"))
                or run.get("head_branch") != "main" or not start <= timestamp(data.get("created_at")) <= end):
            raise ReleaseError("Memories artifact repository or producer attempt mismatch")
    if receipt is not None:
        retained = single_member(api.artifact_bytes(positive(receipt_id), limit=2 * MAX_MANIFEST),
                                 name=RECEIPT, digest=receipt_digest)
        if strict_json(retained) != strict_json(receipt_bytes(pair, workflow)):
            raise ReleaseError("Memories failure receipt does not bind the exact original pair")
    deployment = single_member(api.artifact_bytes(positive(pair["companion-id"]), limit=2 * MAX_MANIFEST),
                               name=DEPLOYMENT, digest=pair["companion-digest"])
    verify_deployment(deployment, pair["version"])
    packages, containers = pinned_inputs(git, pair["sha"])
    staged, paths, policies = {}, {}, {}
    inventory = artifact_inventory(api.artifact_bytes(positive(pair["artifact-id"])), sha=pair["sha"],
        version=pair["version"], digest=pair["artifact-digest"], repository=api.repository, files=staged,
        container_platforms=PLATFORMS, package_paths=paths, package_policies=policies)
    if inventory != {"packages": sorted(packages), "containers": sorted(containers)}:
        raise ReleaseError("Memories release archive differs from the pinned inventories")
    if files is not None:
        files.update(staged, **{DEPLOYMENT: deployment})
    if package_paths is not None:
        package_paths.update(paths)
    if package_policies is not None:
        package_policies.update(policies)
    return inventory


def production_protection(api):
    response = api.get(f"/repos/{api.repository}/environments/production", deadline=api.clock() + 120)
    if (not isinstance(response, dict) or response.get("name") != "production"
            or not isinstance(response.get("deployment_branch_policy"), dict)
            or not isinstance(response.get("protection_rules"), list)
            or not any(isinstance(rule, dict) and rule.get("type") == "required_reviewers"
                       and isinstance(rule.get("reviewers"), list) and rule["reviewers"]
                       for rule in response["protection_rules"])):
        raise ReleaseError("Memories release requires protected production approval")


def _preflight():
    path = str(Path(__file__).resolve().parents[1] / "publish-containers")
    if path not in sys.path:
        sys.path.insert(0, path)
    import publication_preflight
    return publication_preflight


def prove_current_source(api, sha, *, original_sha=""):
    """Retain the exact push-CI and fresh-main proof, including on recovery."""
    helper = _preflight()
    try:
        helper.prove_current_green_source(api.repository, sha, "main", "ci.yml", api.token)
        if original_sha and original_sha != sha and not helper._successful_ci_runs(
                api.repository, original_sha, "main", "ci.yml", api.token):
            raise ReleaseError("Memories recovery source has no successful exact push CI")
    except helper.PreflightError as error:
        raise ReleaseError(str(error)) from error


def destination_preflight(api, values, *, username, password):
    """Version floor and exact destination absence use the established shared probes."""
    if not username or not password:
        raise ReleaseError("Memories destination preflight requires the scoped registry reader")
    helper = _preflight()
    packages = values["inventory"]["packages"]
    images = [f"{REGISTRY}/{name}" for name in values["inventory"]["containers"]]
    try:
        observations = helper.read_external_version_observations(
            api.repository, packages, images, api.token, username, password)
        helper.validate_version_floor(values["version"], observations)
        helper.validate_destination_absence(packages, values["version"], images,
                                            helper.destination_probe(username, password), 10)
    except helper.PreflightError as error:
        raise ReleaseError(str(error)) from error


def recovery_package_preflight(api, values, publication):
    """An occupied NuGet version must contain the retained nonsignature payload."""
    for identity, original in values["package-payloads"].items():
        name, version = identity.lower(), values["version"]
        url = f"https://api.nuget.org/v3-flatcontainer/{name}/{version}/{name}.{version}.nupkg"
        def read():
            from release_state import NoRedirect
            with urllib.request.build_opener(NoRedirect()).open(url, timeout=30) as response:
                if response.status != 200:
                    raise ReleaseError("Memories NuGet recovery preflight did not return HTTP 200")
                return limited_read(response, MAX_ARCHIVE)
        try:
            data = bounded(read, deadline=api.clock() + 60, clock=api.clock)
        except urllib.error.HTTPError as error:
            with error:
                if error.code == 404:
                    continue
                raise ReleaseError("Memories NuGet recovery preflight failed") from error
        if publication.payload_map(data) != original:
            raise ReleaseError("Memories NuGet recovery destination conflicts with the original payload")
