"""CI handoff binding, publisher run-bound evidence, and hexalith.release-verification-handoff.v3 emission."""

from __future__ import annotations

from typing import Any

from canonical import (
    ContractError,
    expect_bool,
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
    FRONTCOMPOSER_RELEASE_WORKFLOW,
    FRONTCOMPOSER_REPOSITORY,
    validate_evaluator,
    validate_policy_projection,
    validate_quality_run,
)
from graph import validate_graph
from manifest import validate_attestation_projection


CI_HANDOFF_SCHEMA = "hexalith.dependency-release-handoff.v1"
VERIFICATION_HANDOFF_SCHEMA = "hexalith.release-verification-handoff.v3"
DEFERRED_HANDOFF_SCHEMA = "hexalith.release-verification-handoff-deferred.v1"
PUBLICATION_STARTED_SCHEMA = "hexalith.publication-started.v1"
PUBLISHER_RESULT_SCHEMA = "hexalith.publisher-result.v1"
RELEASE_DIRECT_JOBS = (
    "verify-source",
    "verify-release-policy",
    "build-publication-candidate",
    "release",
)
JOB_RESULTS = frozenset({"success", "failure", "cancelled", "skipped"})
DENIALS = frozenset(
    {
        "builder-failed",
        "attestation-unavailable",
        "fallback-not-authorized",
        "manifest-invalid",
        "live-verification-failed",
        "classification-blocked",
    }
)
DURABLE_ASSETS = frozenset(
    {
        "publication-candidate.json",
        "dependency-release-handoff.json",
        "release-evidence.json",
        "provenance-attestation.json",
        "attestation-fallback-authorization.json",
    }
)


def validate_ci_handoff(value: Any, raw: bytes) -> dict[str, Any]:
    """Validate one CI handoff and bind its raw digest."""

    document = expect_members(
        value,
        {"schema", "run", "revisions", "evaluator", "dependency_policy", "dependency_graph"},
        "CI handoff",
    )
    if document["schema"] != CI_HANDOFF_SCHEMA:
        raise ContractError(f"CI handoff schema must be {CI_HANDOFF_SCHEMA}")
    run = expect_members(
        document["run"],
        {"repository", "workflow_path", "run_id", "run_attempt", "event", "branch", "candidate"},
        "CI handoff run",
    )
    if run["event"] != "push" or run["branch"] != "main" or run["workflow_path"] != ".github/workflows/ci.yml":
        raise ContractError("CI handoff run must be a push of ci.yml on main")
    revisions = expect_members(document["revisions"], {"base", "candidate", "merge_base"}, "CI handoff revisions")
    if revisions["merge_base"] is not None:
        raise ContractError("push CI handoff merge_base must be null")
    candidate = expect_commit(run["candidate"], "CI handoff candidate")
    if expect_commit(revisions["candidate"], "CI handoff revision candidate") != candidate:
        raise ContractError("CI handoff revisions do not match its run candidate")
    policy = validate_policy_projection(document["dependency_policy"], "CI handoff policy")
    if policy["commit"] != expect_commit(revisions["base"], "CI handoff base"):
        raise ContractError("CI handoff policy commit does not equal revisions.base")
    graph = validate_graph(document["dependency_graph"])
    repository = expect_identity(run["repository"], "CI handoff repository")
    if (
        graph["root"]["repository"] != repository
        or policy["repository"] != repository
        or graph["root"]["commit"] != candidate
    ):
        raise ContractError("CI handoff graph root does not match the candidate, run repository, and policy repository")
    evaluator = validate_evaluator(document["evaluator"], "CI handoff evaluator", candidate=candidate, ci=True)
    if evaluator["caller"]["repository"] != repository or evaluator["caller"]["workflow_path"] != run["workflow_path"]:
        raise ContractError("CI handoff evaluator caller does not match the authenticated run")
    return {
        "schema": CI_HANDOFF_SCHEMA,
        "run": {
            "repository": repository,
            "workflow_path": ".github/workflows/ci.yml",
            "run_id": expect_safe_integer(run["run_id"], "CI handoff run id", minimum=1),
            "run_attempt": expect_safe_integer(run["run_attempt"], "CI handoff run attempt", minimum=1),
            "event": "push",
            "branch": "main",
            "candidate": candidate,
        },
        "revisions": {"base": policy["commit"], "candidate": candidate, "merge_base": None},
        "evaluator": evaluator,
        "dependency_policy": policy,
        "dependency_graph": graph,
        "evidence_sha256": sha256_bytes(raw),
    }


def _validate_release_run_coordinate(value: Any, context: str) -> dict[str, Any]:
    run = expect_members(value, {"repository", "workflow_path", "run_id", "run_attempt"}, context)
    workflow = expect_path(run["workflow_path"], f"{context} workflow", max_depth=16)
    if workflow != FRONTCOMPOSER_RELEASE_WORKFLOW:
        raise ContractError(f"{context} workflow_path must be {FRONTCOMPOSER_RELEASE_WORKFLOW}")
    return {
        "repository": expect_identity(run["repository"], f"{context} repository"),
        "workflow_path": workflow,
        "run_id": expect_safe_integer(run["run_id"], f"{context} run_id", minimum=1),
        "run_attempt": expect_safe_integer(run["run_attempt"], f"{context} run_attempt", minimum=1),
    }


def _validate_assets(value: Any, context: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ContractError(f"{context} assets must be an array")
    normalized_assets: list[dict[str, Any]] = []
    for index, asset in enumerate(value):
        row = expect_members(asset, {"name", "sha256", "size"}, f"{context} asset[{index}]")
        normalized_assets.append(
            {
                "name": expect_string(row["name"], f"{context} asset[{index}] name"),
                "sha256": expect_sha256(row["sha256"], f"{context} asset[{index}] sha256"),
                "size": expect_safe_integer(row["size"], f"{context} asset[{index}] size"),
            }
        )
    names = [asset["name"] for asset in normalized_assets]
    lowered = [name.lower() for name in names]
    if names != sorted(names) or len(lowered) != len(set(lowered)):
        raise ContractError(f"{context} assets must be ASCII case-insensitively unique and sorted by name")
    return normalized_assets


def _validate_manifest_projection(value: Any, context: str) -> dict[str, str] | None:
    if value is None:
        return None
    manifest = expect_members(value, {"schema", "path", "sha256", "seal"}, context)
    if manifest["schema"] != "hexalith.release-evidence.v4" or manifest["path"] != "release-evidence.json":
        raise ContractError(f"{context} projection is not release-evidence v4")
    return {
        "schema": "hexalith.release-evidence.v4",
        "path": "release-evidence.json",
        "sha256": expect_sha256(manifest["sha256"], f"{context} sha256"),
        "seal": expect_sha256(manifest["seal"], f"{context} seal"),
    }


def build_publication_started(value: dict[str, Any]) -> dict[str, Any]:
    """Build and validate closed hexalith.publication-started.v1."""

    doc = expect_members(
        value,
        {"schema", "release_run", "candidate", "version", "tag", "started_at"},
        "publication-started",
    )
    if doc["schema"] != PUBLICATION_STARTED_SCHEMA:
        raise ContractError(f"publication-started schema must be {PUBLICATION_STARTED_SCHEMA}")
    version = expect_version(doc["version"], "publication-started version")
    tag = expect_string(doc["tag"], "publication-started tag")
    if tag != f"v{version}":
        raise ContractError("publication-started tag must equal v + version")
    return {
        "schema": PUBLICATION_STARTED_SCHEMA,
        "release_run": _validate_release_run_coordinate(doc["release_run"], "publication-started release_run"),
        "candidate": expect_commit(doc["candidate"], "publication-started candidate"),
        "version": version,
        "tag": tag,
        "started_at": expect_timestamp(doc["started_at"], "publication-started started_at"),
    }


def build_publisher_result(value: dict[str, Any]) -> dict[str, Any]:
    """Build and validate closed hexalith.publisher-result.v1 for terminal if: always() upload."""

    doc = expect_members(
        value,
        {
            "schema",
            "release_run",
            "candidate",
            "prepublication_denial",
            "publication_started",
            "published",
            "github_release_id",
            "manifest",
            "attestation",
            "assets",
        },
        "publisher-result",
    )
    if doc["schema"] != PUBLISHER_RESULT_SCHEMA:
        raise ContractError(f"publisher-result schema must be {PUBLISHER_RESULT_SCHEMA}")
    denial = doc["prepublication_denial"]
    if denial is not None and denial not in DENIALS:
        raise ContractError("publisher-result prepublication_denial is not closed")
    pub_started = expect_bool(doc["publication_started"], "publisher-result publication_started")
    published = expect_bool(doc["published"], "publisher-result published")
    if published and not pub_started:
        raise ContractError("publisher-result cannot report published without publication_started")
    release_id = doc["github_release_id"]
    if release_id is not None:
        release_id = expect_safe_integer(release_id, "publisher-result github_release_id", minimum=1)
    assets = _validate_assets(doc["assets"], "publisher-result")
    if not published and assets:
        raise ContractError("publisher-result assets must be empty when unpublished")
    attestation = None if doc["attestation"] is None else validate_attestation_projection(doc["attestation"])
    return {
        "schema": PUBLISHER_RESULT_SCHEMA,
        "release_run": _validate_release_run_coordinate(doc["release_run"], "publisher-result release_run"),
        "candidate": expect_commit(doc["candidate"], "publisher-result candidate"),
        "prepublication_denial": denial,
        "publication_started": pub_started,
        "published": published,
        "github_release_id": release_id,
        "manifest": _validate_manifest_projection(doc["manifest"], "publisher-result manifest"),
        "attestation": attestation,
        "assets": assets,
    }


def project_conclusion(job_results: dict[str, str]) -> str:
    """Project the AD-15 three-state conclusion from release.yml's closed direct-needs job IDs."""

    if not isinstance(job_results, dict) or set(job_results) != set(RELEASE_DIRECT_JOBS):
        raise ContractError(f"split handoff job_results must name exactly {sorted(RELEASE_DIRECT_JOBS)}")
    values = []
    for name in RELEASE_DIRECT_JOBS:
        value = job_results[name]
        if value not in JOB_RESULTS:
            raise ContractError(f"split handoff job result {name} is not closed")
        values.append(value)
    if "failure" in values:
        return "failure"
    if "cancelled" in values:
        return "cancelled"
    return "success"


def build_deferred_handoff(value: dict[str, Any]) -> dict[str, Any]:
    """Build and validate closed hexalith.release-verification-handoff-deferred.v1."""

    job_results = value["job_results"]
    conclusion = project_conclusion(job_results)
    release_run = _validate_release_run_coordinate(value["release_run"], "deferred release_run")
    if release_run["repository"] != FRONTCOMPOSER_REPOSITORY:
        raise ContractError("deferred release_run repository must be FrontComposer")
    candidate = None if value["candidate"] is None else expect_commit(value["candidate"], "deferred candidate")
    gate_value = value["publish_gate_variable"]
    if gate_value is not None:
        gate_value = expect_string(gate_value, "deferred publish_gate_variable")
        if not gate_value:
            raise ContractError("deferred publish_gate_variable must be a nonempty string or null")
    error_text = expect_string(value["error"], "deferred error")
    if not error_text or not error_text.isascii() or len(error_text.encode("ascii")) > 512:
        raise ContractError("deferred error must be a nonempty ASCII string of at most 512 bytes")
    return {
        "schema": DEFERRED_HANDOFF_SCHEMA,
        "release_run": {
            **release_run,
            "job_results": {name: job_results[name] for name in RELEASE_DIRECT_JOBS},
            "conclusion": conclusion,
        },
        "deferred": True,
        "reason": "ci-handoff-not-authenticated",
        "candidate": candidate,
        "publish_gate_variable": gate_value,
        "publication_started": False,
        "error": error_text,
    }


def build_verification_handoff(value: dict[str, Any]) -> dict[str, Any]:
    """Build one closed 15-member hexalith.release-verification-handoff.v3 document."""

    job_results = value["job_results"]
    conclusion = project_conclusion(job_results)
    denial = value["prepublication_denial"]
    if denial is not None and denial not in DENIALS:
        raise ContractError("prepublication denial is not a closed reason")
    normalized_assets = _validate_assets(value["assets"], "handoff")
    release = expect_members(
        value["release"],
        {"mode", "version", "tag", "github_release_id", "publication_started", "published", "publish_gate_variable"},
        "handoff release",
    )
    if release["mode"] != "split-publication-v1":
        raise ContractError("handoff release mode must be split-publication-v1")
    for flag in ("publication_started", "published"):
        if not isinstance(release[flag], bool):
            raise ContractError(f"handoff {flag} must be a JSON boolean")
    if release["published"] and not release["publication_started"]:
        raise ContractError("handoff cannot report published without publication_started")
    publication_candidate = value["publication_candidate"]
    if publication_candidate is not None:
        pc = expect_members(
            publication_candidate,
            {"artifact_name", "artifact_id", "run_id", "run_attempt", "archive_sha256", "descriptor_sha256"},
            "publication candidate coordinate",
        )
        publication_candidate = {
            "artifact_name": expect_string(pc["artifact_name"], "publication_candidate.artifact_name"),
            "artifact_id": expect_safe_integer(pc["artifact_id"], "publication_candidate.artifact_id", minimum=1),
            "run_id": expect_safe_integer(pc["run_id"], "publication_candidate.run_id", minimum=1),
            "run_attempt": expect_safe_integer(pc["run_attempt"], "publication_candidate.run_attempt", minimum=1),
            "archive_sha256": expect_sha256(pc["archive_sha256"], "publication_candidate.archive_sha256"),
            "descriptor_sha256": expect_sha256(pc["descriptor_sha256"], "publication_candidate.descriptor_sha256"),
        }
    pub_started_art = value.get("publication_started_artifact")
    if pub_started_art is not None:
        psa = expect_members(
            pub_started_art,
            {"artifact_name", "artifact_id", "archive_sha256"},
            "publication_started_artifact",
        )
        pub_started_art = {
            "artifact_name": expect_string(psa["artifact_name"], "publication_started_artifact.artifact_name"),
            "artifact_id": expect_safe_integer(psa["artifact_id"], "publication_started_artifact.artifact_id", minimum=1),
            "archive_sha256": expect_sha256(psa["archive_sha256"], "publication_started_artifact.archive_sha256"),
        }
    publisher_evidence = value.get("publisher_evidence")
    if publisher_evidence is not None:
        pe = expect_members(
            publisher_evidence,
            {"artifact_name", "artifact_id", "run_id", "run_attempt", "archive_sha256", "result_sha256"},
            "publisher_evidence",
        )
        publisher_evidence = {
            "artifact_name": expect_string(pe["artifact_name"], "publisher_evidence.artifact_name"),
            "artifact_id": expect_safe_integer(pe["artifact_id"], "publisher_evidence.artifact_id", minimum=1),
            "run_id": expect_safe_integer(pe["run_id"], "publisher_evidence.run_id", minimum=1),
            "run_attempt": expect_safe_integer(pe["run_attempt"], "publisher_evidence.run_attempt", minimum=1),
            "archive_sha256": expect_sha256(pe["archive_sha256"], "publisher_evidence.archive_sha256"),
            "result_sha256": expect_sha256(pe["result_sha256"], "publisher_evidence.result_sha256"),
        }
    manifest = _validate_manifest_projection(value["manifest"], "handoff manifest")
    attestation = None if value["attestation"] is None else validate_attestation_projection(value["attestation"])
    gate_value = release["publish_gate_variable"]
    if gate_value is not None:
        gate_value = expect_string(gate_value, "publish gate variable")
        if not gate_value:
            raise ContractError("publish gate variable must be a nonempty string or null")
    candidate = expect_commit(value["candidate"], "handoff candidate")
    quality = None if value["quality_run"] is None else validate_quality_run(value["quality_run"], candidate=candidate)
    release_run = _validate_release_run_coordinate(value["release_run"], "handoff release run")
    return {
        "schema": VERIFICATION_HANDOFF_SCHEMA,
        "release_run": {
            **release_run,
            "job_results": {name: job_results[name] for name in RELEASE_DIRECT_JOBS},
            "conclusion": conclusion,
        },
        "quality_run": quality,
        "ci_handoff": value["ci_handoff"],
        "candidate": candidate,
        "dependency_policy": validate_policy_projection(value["dependency_policy"], "handoff policy"),
        "publication_candidate": publication_candidate,
        "publication_started_artifact": pub_started_art,
        "publisher_evidence": publisher_evidence,
        "release": {
            "mode": "split-publication-v1",
            "version": release["version"],
            "tag": release["tag"],
            "github_release_id": release["github_release_id"],
            "publication_started": release["publication_started"],
            "published": release["published"],
            "publish_gate_variable": gate_value,
        },
        "prepublication_denial": denial,
        "manifest": manifest,
        "attestation": attestation,
        "assets": normalized_assets,
        "evaluator": validate_evaluator(value["evaluator"], "handoff evaluator", candidate=candidate),
    }


def durable_asset_names(run_id: int, run_attempt: int, descriptor_names: list[str], authorization_name: str) -> list[str]:
    """Return the sorted destination names, rejecting any ASCII case-insensitive collision."""

    archive_name = f"publication-candidate-{run_id}-{run_attempt}.zip"
    names = [
        *descriptor_names,
        archive_name,
        "publication-candidate.json",
        "dependency-release-handoff.json",
        "release-evidence.json",
        authorization_name,
    ]
    lowered = [name.lower() for name in names]
    if len(lowered) != len(set(lowered)):
        raise ContractError("destination asset names collide before publication")
    return sorted(names)
