"""Closed hexalith.publication-candidate.v1 descriptor and inner package validation."""

from __future__ import annotations

import re
from typing import Any
import xml.etree.ElementTree as ET

from archive_scan import scan_archive
from canonical import (
    ContractError,
    expect_asset_name,
    expect_commit,
    expect_identity,
    expect_members,
    expect_path,
    expect_safe_integer,
    expect_sha256,
    expect_string,
    expect_version,
    sha256_bytes,
)


DESCRIPTOR_SCHEMA = "hexalith.publication-candidate.v1"
FILE_ROLES = frozenset({"package", "symbol", "evidence", "release-metadata"})
EVIDENCE_FILE_ROLES = frozenset(
    {"sbom", "benchmark_summary", "checksums", "package_inventory", "test_results", "consumer_validation"}
)
BUILDS_REPOSITORY = "github.com/hexalith/hexalith.builds"
BUILDS_CI_WORKFLOW = ".github/workflows/domain-ci.yml"
BUILDS_RELEASE_WORKFLOW = ".github/workflows/domain-release.yml"
FRONTCOMPOSER_REPOSITORY = "github.com/hexalith/hexalith.frontcomposer"
FRONTCOMPOSER_RELEASE_WORKFLOW = ".github/workflows/release.yml"
FRONTCOMPOSER_PUBLISH_WORKFLOW = ".github/workflows/release-publish.yml"
MAX_NOTES_BYTES = 1024 * 1024
_XML_FORBIDDEN_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def validate_quality_run(value: Any, *, candidate: str | None = None) -> dict[str, Any]:
    """Validate the deny-only quality-run projection."""

    run = expect_members(
        value,
        {"repository", "workflow_path", "run_id", "run_attempt", "event", "branch", "head_sha", "conclusion"},
        "quality run",
    )
    if run["event"] != "push" or run["branch"] != "main" or run["conclusion"] != "success":
        raise ContractError("quality run must be the successful push run on main")
    if run["workflow_path"] != ".github/workflows/quality.yml":
        raise ContractError("quality run workflow must be .github/workflows/quality.yml")
    head = expect_commit(run["head_sha"], "quality run head")
    if candidate is not None and head != candidate:
        raise ContractError("quality run head_sha does not match the candidate")
    return {
        "repository": expect_identity(run["repository"], "quality run repository"),
        "workflow_path": ".github/workflows/quality.yml",
        "run_id": expect_safe_integer(run["run_id"], "quality run id", minimum=1),
        "run_attempt": expect_safe_integer(run["run_attempt"], "quality run attempt", minimum=1),
        "event": "push",
        "branch": "main",
        "head_sha": head,
        "conclusion": "success",
    }


def validate_ci_run_coordinate(value: Any) -> dict[str, Any]:
    """Validate the 4-member CI run coordinate carried by publication-candidate.v1."""

    run = expect_members(
        value,
        {"repository", "workflow_path", "run_id", "run_attempt"},
        "publication candidate ci_run",
    )
    if run["workflow_path"] != ".github/workflows/ci.yml":
        raise ContractError("publication candidate ci_run workflow must be .github/workflows/ci.yml")
    return {
        "repository": expect_identity(run["repository"], "ci_run repository"),
        "workflow_path": ".github/workflows/ci.yml",
        "run_id": expect_safe_integer(run["run_id"], "ci_run run_id", minimum=1),
        "run_attempt": expect_safe_integer(run["run_attempt"], "ci_run run_attempt", minimum=1),
    }


def validate_evaluator(
    value: Any,
    context: str = "release evaluator",
    *,
    candidate: str | None = None,
    ci: bool = False,
) -> dict[str, Any]:
    """Validate one AD-13 evaluator projection and recompute its definition digest."""

    from canonical import canonical_digest

    evaluator = expect_members(value, {"caller", "reusable", "actions", "definition_digest"}, context)
    caller = expect_members(
        evaluator["caller"],
        {"repository", "workflow_path", "commit", "blob_sha256"},
        f"{context} caller",
    )
    expect_identity(caller["repository"], f"{context} caller repository")
    expect_path(caller["workflow_path"], f"{context} caller workflow", max_depth=16, max_bytes=240)
    caller_commit = expect_commit(caller["commit"], f"{context} caller commit")
    expect_sha256(caller["blob_sha256"], f"{context} caller blob")
    if candidate is not None and caller_commit != candidate:
        raise ContractError(f"{context} caller commit does not match the candidate")
    reusable = expect_members(
        evaluator["reusable"],
        {"repository", "workflow_path", "commit", "blob_sha256"},
        f"{context} reusable",
    )
    repository = expect_identity(reusable["repository"], f"{context} reusable repository")
    workflow = expect_string(reusable["workflow_path"], f"{context} reusable workflow")
    reusable_commit = expect_commit(reusable["commit"], f"{context} reusable commit")
    if ci:
        if (repository, workflow) != (BUILDS_REPOSITORY, BUILDS_CI_WORKFLOW):
            raise ContractError(f"{context} must select the Builds CI workflow")
    elif (repository, workflow) == (FRONTCOMPOSER_REPOSITORY, FRONTCOMPOSER_PUBLISH_WORKFLOW):
        if (
            caller["repository"] != FRONTCOMPOSER_REPOSITORY
            or caller["workflow_path"] != FRONTCOMPOSER_RELEASE_WORKFLOW
            or candidate is None
            or caller_commit != candidate
            or reusable_commit != candidate
        ):
            raise ContractError(f"{context} must bind FrontComposer release and publisher to the candidate")
    elif (repository, workflow) != (BUILDS_REPOSITORY, BUILDS_RELEASE_WORKFLOW):
        raise ContractError(f"{context} must select an eligible release workflow")
    expect_sha256(reusable["blob_sha256"], f"{context} reusable blob")
    actions = evaluator["actions"]
    if not isinstance(actions, list):
        raise ContractError(f"{context} actions must be an array")
    normalized_actions = []
    for index, action in enumerate(actions):
        row = expect_members(
            action,
            {"repository", "path", "commit", "blob_sha256"},
            f"{context} action[{index}]",
        )
        normalized_actions.append(
            {
                "repository": expect_identity(row["repository"], f"{context} action[{index}] repository"),
                "path": expect_path(row["path"], f"{context} action[{index}] path", max_depth=16),
                "commit": expect_commit(row["commit"], f"{context} action[{index}] commit"),
                "blob_sha256": expect_sha256(row["blob_sha256"], f"{context} action[{index}] blob"),
            }
        )
    action_keys = [
        (row["repository"], row["path"], row["commit"], row["blob_sha256"]) for row in normalized_actions
    ]
    if action_keys != sorted(action_keys) or len(action_keys) != len(set(action_keys)):
        raise ContractError(f"{context} actions must be unique and ordinally sorted")
    materialized = {
        "caller": dict(caller),
        "reusable": {
            "repository": reusable["repository"],
            "workflow_path": reusable["workflow_path"],
            "commit": reusable["commit"],
            "blob_sha256": reusable["blob_sha256"],
        },
        "actions": normalized_actions,
    }
    digest = canonical_digest(materialized)
    if expect_sha256(evaluator["definition_digest"], f"{context} definition digest") != digest:
        raise ContractError(f"{context} definition_digest does not match its canonical bytes")
    return {**materialized, "definition_digest": digest}


def validate_policy_projection(value: Any, context: str = "dependency policy") -> dict[str, str]:
    """Validate the AD-14 policy projection carried by a descriptor."""

    projection = expect_members(value, {"schema", "repository", "path", "commit", "sha256"}, context)
    if projection["schema"] != "hexalith.dependency-graph-policy.v1":
        raise ContractError(f"{context} schema is not the v1 policy schema")
    if expect_string(projection["path"], f"{context} path") != "eng/dependency-graph-policy.json":
        raise ContractError(f"{context} path must be eng/dependency-graph-policy.json")
    return {
        "schema": "hexalith.dependency-graph-policy.v1",
        "repository": expect_identity(projection["repository"], f"{context} repository"),
        "path": "eng/dependency-graph-policy.json",
        "commit": expect_commit(projection["commit"], f"{context} commit"),
        "sha256": expect_sha256(projection["sha256"], f"{context} sha256"),
    }


def validate_release_plan(value: Any, files: dict[str, dict[str, Any]]) -> dict[str, str] | None:
    """Validate a null or closed release plan against descriptor files."""

    if value is None:
        return None
    plan = expect_members(value, {"version", "tag", "release_name", "release_notes_path"}, "release plan")
    version = expect_version(plan["version"], "release plan version")
    tag = expect_string(plan["tag"], "release plan tag")
    name = expect_string(plan["release_name"], "release plan name")
    notes = expect_path(plan["release_notes_path"], "release notes path")
    if tag != f"v{version}" or not name:
        raise ContractError("release plan tag must be v plus the canonical version")
    row = files.get(notes)
    if row is None or row["role"] != "release-metadata" or row["asset_name"] is not None:
        raise ContractError("release notes must be a declared release-metadata file without a destination asset name")
    return {"version": version, "tag": tag, "release_name": name, "release_notes_path": notes}


def validate_evidence_files(
    value: Any,
    plan: dict[str, str] | None,
    files: dict[str, dict[str, Any]],
) -> dict[str, str] | None:
    """Validate the closed FR-24 evidence_files map against declared evidence members."""

    if plan is None:
        if value is not None:
            raise ContractError("evidence_files must be null when release_plan is null")
        return None
    mapping = expect_members(value, set(EVIDENCE_FILE_ROLES), "publication candidate evidence_files")
    normalized: dict[str, str] = {}
    for role_key in sorted(EVIDENCE_FILE_ROLES):
        path = expect_path(mapping[role_key], f"evidence_files.{role_key}")
        row = files.get(path)
        if row is None or row["role"] != "evidence":
            raise ContractError(f"evidence_files.{role_key} must reference a declared evidence file")
        normalized[role_key] = path
    return normalized


def _parse_nuspec_identity(payload: bytes, context: str) -> tuple[str, str]:
    """Parse <metadata>/<id> and <metadata>/<version> from a root .nuspec with DTDs forbidden."""

    if _XML_FORBIDDEN_RE.search(payload) is not None:
        raise ContractError(f"{context} .nuspec must not contain XML DTD or entity declarations")
    try:
        root = ET.fromstring(payload)
    except ET.ParseError as error:
        raise ContractError(f"{context} .nuspec is not well-formed XML") from error
    metadata = None
    for child in root:
        if child.tag.rsplit("}", 1)[-1] == "metadata":
            metadata = child
            break
    if metadata is None:
        raise ContractError(f"{context} .nuspec has no metadata element")
    package_id = None
    package_version = None
    for child in metadata:
        local = child.tag.rsplit("}", 1)[-1]
        if local == "id":
            if package_id is not None:
                raise ContractError(f"{context} .nuspec contains duplicate id elements")
            package_id = (child.text or "").strip()
        elif local == "version":
            if package_version is not None:
                raise ContractError(f"{context} .nuspec contains duplicate version elements")
            package_version = (child.text or "").strip()
    if not package_id or not package_version:
        raise ContractError(f"{context} .nuspec requires non-empty id and version")
    return package_id, package_version


def validate_inner_packages(
    descriptor: dict[str, Any],
    members: dict[str, bytes],
    *,
    release_package_ids: list[str] | tuple[str, ...] | None = None,
) -> list[dict[str, str]]:
    """Scan inner .nupkg/.snupkg archives under AD-7 caps and validate .nuspec bijection."""

    plan = descriptor["release_plan"]
    if plan is None:
        return []
    expected_version = plan["version"]
    package_rows = [row for row in descriptor["files"] if row["role"] == "package"]
    symbol_rows = [row for row in descriptor["files"] if row["role"] == "symbol"]
    if not package_rows:
        raise ContractError("releasable publication candidate has no package files")

    seen_packages: dict[str, dict[str, str]] = {}
    seen_symbols: dict[str, dict[str, str]] = {}

    for row in (*package_rows, *symbol_rows):
        role = row["role"]
        path = row["path"]
        asset_name = row["asset_name"]
        payload = members.get(path)
        if payload is None:
            raise ContractError(f"missing {role} archive bytes for {path}")
        inner_members = scan_archive(payload)
        nuspecs = []
        for inner in inner_members:
            if inner.name.lower() == ".signature.p7s":
                raise ContractError(f"{path} must not contain a pre-existing .signature.p7s")
            if "/" not in inner.name and inner.name.lower().endswith(".nuspec"):
                nuspecs.append(inner)
        if len(nuspecs) != 1:
            raise ContractError(f"{path} must contain exactly one root .nuspec file")
        package_id, package_version = _parse_nuspec_identity(nuspecs[0].payload, path)
        if package_version != expected_version:
            raise ContractError(f"{path} .nuspec version {package_version!r} does not match {expected_version!r}")
        if nuspecs[0].name.lower() != f"{package_id.lower()}.nuspec":
            raise ContractError(f"{path} root .nuspec name does not match package id {package_id!r}")
        expected_ext = ".nupkg" if role == "package" else ".snupkg"
        if asset_name.lower() != f"{package_id.lower()}.{expected_version.lower()}{expected_ext}":
            raise ContractError(f"{path} asset name {asset_name!r} does not match {package_id}.{expected_version}{expected_ext}")
        bucket = seen_packages if role == "package" else seen_symbols
        if package_id in bucket or package_id.lower() in {k.lower() for k in bucket}:
            raise ContractError(f"duplicate {role} package id {package_id!r}")
        bucket[package_id] = {
            "package_id": package_id,
            "version": package_version,
            "path": path,
            "asset_name": asset_name,
            "sha256": row["sha256"],
        }

    if release_package_ids is not None:
        expected_ids = sorted(release_package_ids)
        if len(expected_ids) != len(set(expected_ids)) or not expected_ids:
            raise ContractError("active policy release_package_ids must be a non-empty unique sorted list")
        if sorted(seen_packages) != expected_ids:
            raise ContractError(
                f"candidate packages {sorted(seen_packages)} do not match active policy release_package_ids {expected_ids}"
            )
        if seen_symbols and not set(seen_symbols).issubset(set(expected_ids)):
            raise ContractError("candidate symbol packages include ids outside active policy release_package_ids")
    elif seen_symbols and not set(seen_symbols).issubset(set(seen_packages)):
        raise ContractError("candidate symbol packages include ids without matching primary packages")

    resolved: list[dict[str, str]] = []
    for package_id in sorted(seen_packages):
        pkg = seen_packages[package_id]
        sym = seen_symbols.get(package_id)
        resolved.append(
            {
                "package_id": package_id,
                "version": pkg["version"],
                "artifact_path": pkg["path"],
                "asset_name": pkg["asset_name"],
                "checksum": pkg["sha256"],
                "symbol_artifact": None if sym is None else sym["path"],
                "symbol_checksum": None if sym is None else sym["sha256"],
            }
        )
    return resolved


def validate_descriptor(value: Any, members: dict[str, bytes] | None = None) -> dict[str, Any]:
    """Validate one publication-candidate descriptor and, when supplied, its archive bytes."""

    document = expect_members(
        value,
        {
            "schema",
            "release_run",
            "ci_run",
            "quality_run",
            "candidate",
            "ci_handoff_sha256",
            "dependency_policy",
            "evaluator",
            "release_plan",
            "evidence_files",
            "files",
        },
        "publication candidate",
    )
    if document["schema"] != DESCRIPTOR_SCHEMA:
        raise ContractError(f"publication candidate schema must be {DESCRIPTOR_SCHEMA}")
    release_run = expect_members(
        document["release_run"],
        {"repository", "workflow_path", "run_id", "run_attempt"},
        "publication candidate release_run",
    )
    normalized_run = {
        "repository": expect_identity(release_run["repository"], "release_run repository"),
        "workflow_path": expect_path(release_run["workflow_path"], "release_run workflow", max_depth=16),
        "run_id": expect_safe_integer(release_run["run_id"], "release_run run_id", minimum=1),
        "run_attempt": expect_safe_integer(release_run["run_attempt"], "release_run run_attempt", minimum=1),
    }
    candidate = expect_commit(document["candidate"], "publication candidate commit")
    ci_run = validate_ci_run_coordinate(document["ci_run"])
    quality = validate_quality_run(document["quality_run"], candidate=candidate)
    if ci_run["repository"] != normalized_run["repository"] or quality["repository"] != normalized_run["repository"]:
        raise ContractError("publication candidate ci_run and quality_run must match release_run repository")
    files = document["files"]
    if not isinstance(files, list):
        raise ContractError("publication candidate files must be an array")
    normalized_files: list[dict[str, Any]] = []
    asset_names: list[str] = []
    for index, row in enumerate(files):
        item = expect_members(row, {"path", "asset_name", "sha256", "size", "role"}, f"files[{index}]")
        path = expect_path(item["path"], f"files[{index}] path")
        role = expect_string(item["role"], f"files[{index}] role")
        if role not in FILE_ROLES:
            raise ContractError(f"files[{index}] role is not closed")
        asset_name = None if item["asset_name"] is None else expect_asset_name(item["asset_name"], f"files[{index}] asset_name")
        if role == "release-metadata" and asset_name is not None:
            raise ContractError(f"files[{index}] release metadata cannot be a destination asset")
        if role != "release-metadata" and asset_name is None:
            raise ContractError(f"files[{index}] requires a destination asset name")
        normalized_files.append(
            {
                "path": path,
                "asset_name": asset_name,
                "sha256": expect_sha256(item["sha256"], f"files[{index}] sha256"),
                "size": expect_safe_integer(item["size"], f"files[{index}] size"),
                "role": role,
            }
        )
        if asset_name is not None:
            asset_names.append(asset_name)
    paths = [row["path"] for row in normalized_files]
    lowered_assets = [name.lower() for name in asset_names]
    if paths != sorted(paths) or len(paths) != len(set(paths)) or len(lowered_assets) != len(set(lowered_assets)):
        raise ContractError("publication candidate files or destination asset names are not unique and sorted")
    file_map = {row["path"]: row for row in normalized_files}
    plan = validate_release_plan(document["release_plan"], file_map)
    evidence_files = validate_evidence_files(document["evidence_files"], plan, file_map)
    result = {
        "schema": DESCRIPTOR_SCHEMA,
        "release_run": normalized_run,
        "ci_run": ci_run,
        "quality_run": quality,
        "candidate": candidate,
        "ci_handoff_sha256": expect_sha256(document["ci_handoff_sha256"], "ci handoff sha256"),
        "dependency_policy": validate_policy_projection(document["dependency_policy"]),
        "evaluator": validate_evaluator(document["evaluator"], candidate=candidate),
        "release_plan": plan,
        "evidence_files": evidence_files,
        "files": normalized_files,
    }
    if members is not None:
        declared = set(file_map)
        actual = set(members) - {"publication-candidate.json"}
        if declared != actual:
            raise ContractError("publication archive members do not match the descriptor inventory")
        for path, row in file_map.items():
            payload = members[path]
            if len(payload) != row["size"] or sha256_bytes(payload) != row["sha256"]:
                raise ContractError(f"publication archive member {path} does not match its descriptor digest")
            if row["role"] == "release-metadata" and (len(payload) > MAX_NOTES_BYTES or b"\x00" in payload):
                raise ContractError("release notes must be UTF-8 of at most 1 MiB")
            if row["role"] == "release-metadata":
                payload.decode("utf-8")
    return result
