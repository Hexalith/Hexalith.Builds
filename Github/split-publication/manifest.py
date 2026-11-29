"""hexalith.release-evidence.v4 sealing and offline verification.

Implements the complete closed 17-member AD-17 hexalith.release-evidence.v4 schema.
Legacy v2 and v3 manifests remain byte-preserved audit evidence and are never resealed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from canonical import (
    ContractError,
    RELEASE_DEFINITION_FILES,
    canonical_bytes,
    canonical_digest,
    expect_commit,
    expect_identity,
    expect_members,
    expect_path,
    expect_safe_integer,
    expect_sha256,
    expect_string,
    expect_timestamp,
    expect_version,
    sha256_bytes,
)
from descriptor import (
    BUILDS_RELEASE_WORKFLOW,
    BUILDS_REPOSITORY,
    FRONTCOMPOSER_PUBLISH_WORKFLOW,
    FRONTCOMPOSER_RELEASE_WORKFLOW,
    FRONTCOMPOSER_REPOSITORY,
    validate_policy_projection,
    validate_quality_run,
)
from graph import validate_graph


MANIFEST_SCHEMA = "hexalith.release-evidence.v4"
ATTESTED_BUNDLE = "provenance-attestation.json"
FALLBACK_RECORD = "attestation-fallback-authorization.json"
MANIFEST_PATH = "release-evidence.json"
FRONTCOMPOSER_WORKFLOW_REF = "Hexalith/Hexalith.FrontComposer/.github/workflows/release.yml@refs/heads/main"


def compute_helper_content_sha256(action_root: Path, repo_prefix: str = "Github/split-publication") -> str:
    """Compute AD-5 canonical SHA-256 over every regular file under the action directory."""

    prefix = expect_path(repo_prefix, "helper action repo prefix", max_depth=8)
    mapping: dict[str, str] = {}
    for path in sorted(action_root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        if path.suffix in {".pyc", ".pyo"} or "__pycache__" in path.parts or "tests" in path.relative_to(action_root).parts:
            continue
        relative = path.relative_to(action_root).as_posix()
        mapping[f"{prefix}/{relative}"] = sha256_bytes(path.read_bytes())
    if not mapping:
        raise ContractError("helper action directory contains no regular files")
    return canonical_digest(mapping)


def validate_attestation_projection(value: Any) -> dict[str, Any]:
    """Validate the closed AD-15 attestation projection."""

    projection = expect_members(value, {"status", "bundle", "fallback"}, "attestation")
    status = expect_string(projection["status"], "attestation status")
    if status == "attested":
        bundle = expect_members(projection["bundle"], {"path", "sha256"}, "attestation bundle")
        if projection["fallback"] is not None or bundle["path"] != ATTESTED_BUNDLE:
            raise ContractError("an attested projection requires provenance-attestation.json and no fallback")
        return {
            "status": "attested",
            "bundle": {"path": ATTESTED_BUNDLE, "sha256": expect_sha256(bundle["sha256"], "attestation bundle sha256")},
            "fallback": None,
        }
    if status == "approved-unsupported":
        fallback = expect_members(projection["fallback"], {"path", "sha256"}, "attestation fallback")
        if projection["bundle"] is not None or fallback["path"] != FALLBACK_RECORD:
            raise ContractError("an approved fallback requires attestation-fallback-authorization.json and no bundle")
        return {
            "status": "approved-unsupported",
            "bundle": None,
            "fallback": {
                "path": FALLBACK_RECORD,
                "sha256": expect_sha256(fallback["sha256"], "attestation fallback sha256"),
            },
        }
    raise ContractError("attestation status must be attested or approved-unsupported")


def validate_packages(value: Any, *, candidate: str, version: str, attestation_status: str) -> list[dict[str, Any]]:
    """Validate the closed ordinally package_id-sorted AD-17 packages array."""

    if not isinstance(value, list) or not value:
        raise ContractError("manifest packages must be a non-empty array")
    normalized: list[dict[str, Any]] = []
    for index, entry in enumerate(value):
        row = expect_members(
            entry,
            {
                "package_id",
                "version",
                "commit_sha",
                "artifact_path",
                "checksum",
                "symbol_artifact",
                "symbol_checksum",
                "sbom_component",
                "attestation_status",
                "publish_status",
            },
            f"manifest packages[{index}]",
        )
        package_id = expect_string(row["package_id"], f"packages[{index}].package_id")
        if not package_id or not package_id.isascii():
            raise ContractError(f"packages[{index}].package_id must be a non-empty ASCII string")
        row_version = expect_version(row["version"], f"packages[{index}].version")
        if row_version != version:
            raise ContractError(f"packages[{index}].version must match manifest tag version")
        row_commit = expect_commit(row["commit_sha"], f"packages[{index}].commit_sha")
        if row_commit != candidate:
            raise ContractError(f"packages[{index}].commit_sha must match manifest commit_sha")
        artifact_path = expect_path(row["artifact_path"], f"packages[{index}].artifact_path")
        checksum = expect_sha256(row["checksum"], f"packages[{index}].checksum")
        symbol_artifact = row["symbol_artifact"]
        symbol_checksum = row["symbol_checksum"]
        if symbol_artifact is None and symbol_checksum is None:
            norm_sym_path = None
            norm_sym_hash = None
        elif symbol_artifact is not None and symbol_checksum is not None:
            norm_sym_path = expect_path(symbol_artifact, f"packages[{index}].symbol_artifact")
            norm_sym_hash = expect_sha256(symbol_checksum, f"packages[{index}].symbol_checksum")
        else:
            raise ContractError(f"packages[{index}] symbol_artifact and symbol_checksum must both be null or both be set")
        if expect_string(row["sbom_component"], f"packages[{index}].sbom_component") != package_id:
            raise ContractError(f"packages[{index}].sbom_component must equal package_id")
        if expect_string(row["attestation_status"], f"packages[{index}].attestation_status") != attestation_status:
            raise ContractError(f"packages[{index}].attestation_status must equal manifest attestation.status")
        if expect_string(row["publish_status"], f"packages[{index}].publish_status") != "pending":
            raise ContractError(f"packages[{index}].publish_status must be literal 'pending' in sealed manifest")
        normalized.append(
            {
                "package_id": package_id,
                "version": row_version,
                "commit_sha": row_commit,
                "artifact_path": artifact_path,
                "checksum": checksum,
                "symbol_artifact": norm_sym_path,
                "symbol_checksum": norm_sym_hash,
                "sbom_component": package_id,
                "attestation_status": attestation_status,
                "publish_status": "pending",
            }
        )
    ids = [row["package_id"] for row in normalized]
    if ids != sorted(ids) or len(ids) != len(set(ids)):
        raise ContractError("manifest packages must be unique and ordinally sorted by package_id")
    return normalized


def validate_release_definition_fingerprints(value: Any) -> dict[str, str]:
    """Validate the closed AD-12 RELEASE_DEFINITION_FILES fingerprint map."""

    mapping = expect_members(value, set(RELEASE_DEFINITION_FILES), "release_definition_fingerprints")
    return {
        path: expect_sha256(mapping[path], f"release_definition_fingerprints[{path}]")
        for path in sorted(RELEASE_DEFINITION_FILES)
    }


def validate_helper_version(value: Any) -> dict[str, str]:
    """Validate the closed AD-17 helper_version object."""

    helper = expect_members(value, {"version", "content_sha256"}, "helper_version")
    return {
        "version": expect_version(helper["version"], "helper_version.version"),
        "content_sha256": expect_sha256(helper["content_sha256"], "helper_version.content_sha256"),
    }


def validate_workflow_provenance(value: Any, candidate: str) -> dict[str, Any]:
    """Validate AD-17 workflow provenance and recompute its definition digest."""

    provenance = expect_members(value, {"ci", "release", "definition_digest"}, "workflow provenance")
    ci = expect_members(provenance["ci"], {"run", "evidence_sha256"}, "workflow provenance ci")
    run = expect_members(
        ci["run"],
        {"repository", "workflow_path", "run_id", "run_attempt", "event", "branch", "head_sha"},
        "workflow provenance ci run",
    )
    if run["event"] != "push" or run["branch"] != "main" or run["workflow_path"] != ".github/workflows/ci.yml":
        raise ContractError("workflow provenance CI run must be the push of ci.yml on main")
    head = expect_commit(run["head_sha"], "workflow provenance CI head")
    if head != candidate:
        raise ContractError("workflow provenance CI head does not match the candidate")
    release = expect_members(
        provenance["release"],
        {"caller", "reusable", "builds_execution_sha"},
        "workflow provenance release",
    )
    caller = expect_members(
        release["caller"],
        {"repository", "workflow_path", "commit", "blob_sha256"},
        "workflow provenance caller",
    )
    reusable = expect_members(
        release["reusable"],
        {"repository", "workflow_path", "commit", "blob_sha256"},
        "workflow provenance reusable",
    )
    builds_sha = expect_commit(release["builds_execution_sha"], "builds execution sha")
    normalized = {
        "ci": {
            "run": {
                "repository": expect_identity(run["repository"], "workflow provenance CI repository"),
                "workflow_path": ".github/workflows/ci.yml",
                "run_id": expect_safe_integer(run["run_id"], "workflow provenance CI run", minimum=1),
                "run_attempt": expect_safe_integer(run["run_attempt"], "workflow provenance CI attempt", minimum=1),
                "event": "push",
                "branch": "main",
                "head_sha": head,
            },
            "evidence_sha256": expect_sha256(ci["evidence_sha256"], "workflow provenance CI evidence"),
        },
        "release": {
            "caller": {
                "repository": expect_identity(caller["repository"], "workflow provenance caller repository"),
                "workflow_path": expect_path(caller["workflow_path"], "workflow provenance caller workflow", max_depth=16),
                "commit": expect_commit(caller["commit"], "workflow provenance caller commit"),
                "blob_sha256": expect_sha256(caller["blob_sha256"], "workflow provenance caller blob"),
            },
            "reusable": {
                "repository": expect_identity(reusable["repository"], "workflow provenance reusable repository"),
                "workflow_path": expect_string(reusable["workflow_path"], "workflow provenance reusable workflow"),
                "commit": expect_commit(reusable["commit"], "workflow provenance reusable commit"),
                "blob_sha256": expect_sha256(reusable["blob_sha256"], "workflow provenance reusable blob"),
            },
            "builds_execution_sha": builds_sha,
        },
    }
    caller = normalized["release"]["caller"]
    reusable = normalized["release"]["reusable"]
    if reusable["repository"] == FRONTCOMPOSER_REPOSITORY:
        if (
            reusable["workflow_path"] != FRONTCOMPOSER_PUBLISH_WORKFLOW
            or reusable["commit"] != candidate
            or caller["repository"] != FRONTCOMPOSER_REPOSITORY
            or caller["workflow_path"] != FRONTCOMPOSER_RELEASE_WORKFLOW
            or caller["commit"] != candidate
            or normalized["ci"]["run"]["repository"] != FRONTCOMPOSER_REPOSITORY
        ):
            raise ContractError("workflow provenance must bind the FrontComposer caller and publisher to the candidate")
    elif (
        reusable["repository"] != BUILDS_REPOSITORY
        or reusable["workflow_path"] != BUILDS_RELEASE_WORKFLOW
        or reusable["commit"] != builds_sha
    ):
        raise ContractError("workflow provenance reusable coordinate is not the selected Builds execution SHA")
    digest = canonical_digest({"ci": normalized["ci"], "release": normalized["release"]})
    if expect_sha256(provenance["definition_digest"], "workflow provenance digest") != digest:
        raise ContractError("workflow provenance definition_digest does not match its canonical bytes")
    return {**normalized, "definition_digest": digest}


def seal_manifest(
    *,
    commit_sha: str,
    tag: str,
    run_id: int,
    workflow_ref: str,
    sbom_hash: str,
    benchmark_summary_hash: str,
    packages: list[dict[str, Any]],
    release_definition_fingerprints: dict[str, str],
    package_set_fingerprint: str,
    helper_version: dict[str, str],
    dependency_graph: dict[str, Any],
    dependency_policy: dict[str, Any],
    quality_run: dict[str, Any],
    attestation: dict[str, Any],
    workflow_provenance: dict[str, Any],
    sealed_at: str,
) -> dict[str, Any]:
    """Seal a complete closed 17-member hexalith.release-evidence.v4 manifest."""

    candidate = expect_commit(commit_sha, "manifest commit_sha")
    tag_text = expect_string(tag, "manifest tag")
    if not tag_text.startswith("v"):
        raise ContractError("manifest tag must start with 'v'")
    version = expect_version(tag_text[1:], "manifest tag version")
    attestation_projection = validate_attestation_projection(attestation)
    body = {
        "manifest_schema": MANIFEST_SCHEMA,
        "commit_sha": candidate,
        "tag": tag_text,
        "run_id": expect_safe_integer(run_id, "manifest run_id", minimum=1),
        "workflow_ref": expect_string(workflow_ref, "manifest workflow_ref"),
        "sbom_hash": expect_sha256(sbom_hash, "manifest sbom_hash"),
        "benchmark_summary_hash": expect_sha256(benchmark_summary_hash, "manifest benchmark_summary_hash"),
        "packages": validate_packages(
            packages,
            candidate=candidate,
            version=version,
            attestation_status=attestation_projection["status"],
        ),
        "release_definition_fingerprints": validate_release_definition_fingerprints(release_definition_fingerprints),
        "package_set_fingerprint": expect_sha256(package_set_fingerprint, "manifest package_set_fingerprint"),
        "helper_version": validate_helper_version(helper_version),
        "dependency_graph": validate_graph(dependency_graph),
        "dependency_policy": validate_policy_projection(dependency_policy),
        "quality_run": validate_quality_run(quality_run, candidate=candidate),
        "attestation": attestation_projection,
        "workflow_provenance": validate_workflow_provenance(workflow_provenance, candidate),
    }
    if body["dependency_graph"]["root"]["commit"] != candidate:
        raise ContractError("manifest candidate does not match the sealed graph")
    sealed = {
        **body,
        "seal": {
            "algorithm": "sha256",
            "hash": sha256_bytes(canonical_bytes(body)),
            "sealed_at": expect_timestamp(sealed_at, "manifest sealed_at"),
        },
    }
    return verify_manifest(sealed, candidate)


def verify_manifest(value: Any, candidate: str) -> dict[str, Any]:
    """Offline-verify a closed 17-member hexalith.release-evidence.v4 manifest."""

    expected_candidate = expect_commit(candidate, "expected candidate")
    document = expect_members(
        value,
        {
            "manifest_schema",
            "commit_sha",
            "tag",
            "run_id",
            "workflow_ref",
            "sbom_hash",
            "benchmark_summary_hash",
            "packages",
            "release_definition_fingerprints",
            "package_set_fingerprint",
            "helper_version",
            "dependency_graph",
            "dependency_policy",
            "quality_run",
            "attestation",
            "workflow_provenance",
            "seal",
        },
        "release manifest",
    )
    if document["manifest_schema"] != MANIFEST_SCHEMA:
        raise ContractError(f"release manifest schema must be {MANIFEST_SCHEMA}")
    commit_sha = expect_commit(document["commit_sha"], "manifest commit_sha")
    if commit_sha != expected_candidate:
        raise ContractError("manifest commit_sha does not match the authenticated candidate")
    tag_text = expect_string(document["tag"], "manifest tag")
    if not tag_text.startswith("v"):
        raise ContractError("manifest tag must start with 'v'")
    version = expect_version(tag_text[1:], "manifest tag version")
    workflow_ref = expect_string(document["workflow_ref"], "manifest workflow_ref")
    if not workflow_ref or not workflow_ref.isascii():
        raise ContractError("manifest workflow_ref must be a non-empty ASCII string")
    seal = expect_members(document["seal"], {"algorithm", "hash", "sealed_at"}, "manifest seal")
    if seal["algorithm"] != "sha256":
        raise ContractError("manifest seal algorithm must be sha256")
    body = {key: document[key] for key in document if key != "seal"}
    graph = validate_graph(body["dependency_graph"])
    policy = validate_policy_projection(body["dependency_policy"])
    quality = validate_quality_run(body["quality_run"], candidate=expected_candidate)
    attestation = validate_attestation_projection(body["attestation"])
    provenance = validate_workflow_provenance(body["workflow_provenance"], expected_candidate)
    if (
        provenance["release"]["reusable"]["repository"] == FRONTCOMPOSER_REPOSITORY
        and workflow_ref != FRONTCOMPOSER_WORKFLOW_REF
    ):
        raise ContractError(f"FrontComposer manifest workflow_ref must be {FRONTCOMPOSER_WORKFLOW_REF}")
    if graph["root"]["commit"] != expected_candidate:
        raise ContractError("manifest candidate does not match the sealed graph")
    normalized = {
        "manifest_schema": MANIFEST_SCHEMA,
        "commit_sha": commit_sha,
        "tag": tag_text,
        "run_id": expect_safe_integer(body["run_id"], "manifest run_id", minimum=1),
        "workflow_ref": workflow_ref,
        "sbom_hash": expect_sha256(body["sbom_hash"], "manifest sbom_hash"),
        "benchmark_summary_hash": expect_sha256(body["benchmark_summary_hash"], "manifest benchmark_summary_hash"),
        "packages": validate_packages(
            body["packages"],
            candidate=expected_candidate,
            version=version,
            attestation_status=attestation["status"],
        ),
        "release_definition_fingerprints": validate_release_definition_fingerprints(body["release_definition_fingerprints"]),
        "package_set_fingerprint": expect_sha256(body["package_set_fingerprint"], "manifest package_set_fingerprint"),
        "helper_version": validate_helper_version(body["helper_version"]),
        "dependency_graph": graph,
        "dependency_policy": policy,
        "quality_run": quality,
        "attestation": attestation,
        "workflow_provenance": provenance,
    }
    digest = sha256_bytes(canonical_bytes(normalized))
    if expect_sha256(seal["hash"], "manifest seal hash") != digest:
        raise ContractError("manifest seal does not match its canonical body")
    return {
        **normalized,
        "seal": {
            "algorithm": "sha256",
            "hash": digest,
            "sealed_at": expect_timestamp(seal["sealed_at"], "manifest sealed_at"),
        },
    }
