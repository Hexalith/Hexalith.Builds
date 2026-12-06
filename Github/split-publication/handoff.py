"""CI handoff binding, publisher run-bound evidence, and hexalith.release-verification-handoff.v3 emission."""

from __future__ import annotations

from typing import Any

from archive_scan import scan_archive
from canonical import (
    ContractError,
    canonical_bytes,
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
    parse_json,
    sha256_bytes,
)
from descriptor import (
    FRONTCOMPOSER_RELEASE_WORKFLOW,
    FRONTCOMPOSER_REPOSITORY,
    validate_ci_run_coordinate,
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
PUBLICATION_STARTED_NAME = "publication-started.json"
MARKER_ARCHIVE_LIMIT = 128 * 1024
MARKER_LIMIT = 16 * 1024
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


def authenticate_ci_handoff(
    raw: bytes, digest: str, run: dict[str, Any], *, candidate: str
) -> dict[str, Any]:
    """Verify exact raw CI bytes against independently authenticated coordinates."""

    if sha256_bytes(raw) != expect_sha256(digest, "authenticated raw CI digest"):
        raise ContractError("CI handoff does not match the authenticated raw digest")
    selected = validate_ci_run_coordinate(run)
    ci = validate_ci_handoff(parse_json(raw, "authenticated CI handoff", max_bytes=16 * 1024 * 1024), raw)
    if any(ci["run"][key] != value for key, value in selected.items()) or ci["run"]["candidate"] != candidate:
        raise ContractError("CI handoff does not match the authenticated CI run and candidate")
    return ci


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


def authenticate_marker_archive(archive: bytes, expected_sha256: str) -> tuple[bytes, dict[str, Any]]:
    """Authenticate and decode the sole permissible member of a marker upload."""

    if len(archive) > MARKER_ARCHIVE_LIMIT:
        raise ContractError("publication-started archive exceeds its size ceiling")
    if sha256_bytes(archive) != expect_sha256(expected_sha256, "authenticated marker archive digest"):
        raise ContractError("publication-started archive does not match its authenticated digest")
    members = scan_archive(archive, max_members=1, max_member_uncompressed=MARKER_LIMIT)
    if len(members) != 1 or members[0].name != PUBLICATION_STARTED_NAME:
        raise ContractError("marker archive must contain only publication-started.json")
    raw = members[0].payload
    return raw, build_publication_started(parse_json(raw, "publication-started", max_bytes=MARKER_LIMIT))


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


def emit_authenticated_handoff(
    value: dict[str, Any],
    *,
    release_run: dict[str, Any],
    candidate: str,
    ci_run: dict[str, Any],
    ci_raw: bytes | None,
    ci_sha256: str | None,
    ci_absence: dict[str, Any] | None,
    publisher_raw: bytes | None = None,
    marker_archive: bytes | None = None,
) -> dict[str, bytes]:
    """Emit the fixed AD-15 pair, or one sentinel after exact-run absence."""

    release_run = _validate_release_run_coordinate(release_run, "authenticated Release")
    candidate = expect_commit(candidate, "authenticated Release candidate")
    if (
        release_run["repository"] != FRONTCOMPOSER_REPOSITORY
        or value.get("release_run") != release_run
        or value.get("candidate") != candidate
    ):
        raise ContractError("handoff does not bind the authenticated Release run and candidate")
    selected_ci = validate_ci_run_coordinate(ci_run)
    if selected_ci["repository"] != release_run["repository"]:
        raise ContractError("authenticated CI and Release repositories differ")
    if ci_raw is None and ci_sha256 is None:
        absence = expect_members(ci_absence, {"run", "head_sha", "artifact_names"}, "authenticated CI absence")
        names = absence["artifact_names"]
        expected_name = f"dependency-release-handoff-{selected_ci['run_id']}-{selected_ci['run_attempt']}"
        if (
            validate_ci_run_coordinate(absence["run"]) != selected_ci
            or expect_commit(absence["head_sha"], "CI absence run head") != candidate
            or not isinstance(names, list)
            or any(not isinstance(name, str) or not name for name in names)
            or any(name.lower() == expected_name for name in names)
        ):
            raise ContractError("CI absence is not established by the authenticated run artifact listing")
        if publisher_raw is not None or marker_archive is not None:
            raise ContractError("deferred handoff cannot carry publisher or start-marker evidence")
        sentinel = build_deferred_handoff(expect_members(
            value, {"release_run", "candidate", "job_results", "publish_gate_variable", "error"}, "fixed deferred handoff"
        ))
        jobs = sentinel["release_run"]["job_results"]
        if jobs["verify-source"] == "success" or jobs["release"] != "skipped":
            raise ContractError("deferred handoff requires failed or unavailable CI authentication and a skipped publisher")
        return {"release-verification-handoff.deferred.json": canonical_bytes(sentinel)}
    if ci_raw is None or ci_sha256 is None or ci_absence is not None:
        raise ContractError("expected exactly one authenticated CI evidence source")
    ci = authenticate_ci_handoff(ci_raw, ci_sha256, selected_ci, candidate=candidate)
    doc = build_verification_handoff(value)
    builder_succeeded = doc["release_run"]["job_results"]["build-publication-candidate"] == "success"
    if builder_succeeded != (doc["publication_candidate"] is not None):
        raise ContractError("v3 publication_candidate is required exactly when the candidate builder succeeds")
    if doc["ci_handoff"] != {**selected_ci, "evidence_sha256": ci["evidence_sha256"]}:
        raise ContractError("v3 CI projection does not match the exact authenticated raw CI handoff")
    if doc["dependency_policy"] != ci["dependency_policy"]:
        raise ContractError("v3 prior-base policy does not match the authenticated CI handoff")
    caller = doc["evaluator"]["caller"]
    if caller["repository"] != release_run["repository"] or caller["workflow_path"] != release_run["workflow_path"]:
        raise ContractError("v3 evaluator does not match the authenticated Release run")
    if doc["quality_run"] is not None and doc["quality_run"]["repository"] != release_run["repository"]:
        raise ContractError("v3 quality run belongs to a different repository")
    run_suffix = f"{release_run['run_id']}-{release_run['run_attempt']}"
    for field, prefix in (
        ("publication_candidate", "publication-candidate"),
        ("publication_started_artifact", "publication-started"),
        ("publisher_evidence", "release-publisher-evidence"),
    ):
        coordinate = doc[field]
        if coordinate is not None and (
            coordinate["artifact_name"] != f"{prefix}-{run_suffix}"
            or coordinate.get("run_id", release_run["run_id"]) != release_run["run_id"]
            or coordinate.get("run_attempt", release_run["run_attempt"]) != release_run["run_attempt"]
        ):
            raise ContractError(f"v3 {field} belongs to a different Release attempt")
    release = doc["release"]
    if release["version"] is None:
        if release["tag"] is not None or release["publication_started"]:
            raise ContractError("v3 publication requires a release version and tag")
    elif release["tag"] != "v" + expect_version(release["version"], "v3 release version"):
        raise ContractError("v3 release tag does not match the release version")
    if release["publication_started"] and release["publish_gate_variable"] != "true":
        raise ContractError("v3 cannot report a publication start without the exact enabled gate")
    marker_coordinate = doc["publication_started_artifact"]
    if release["publication_started"] != (marker_coordinate is not None and marker_archive is not None):
        raise ContractError("v3 publication-started claim does not match its marker evidence")
    if (marker_coordinate is None) != (marker_archive is None):
        raise ContractError("v3 publication-started artifact and exact marker must be paired")
    if marker_archive is not None:
        _, marker = authenticate_marker_archive(marker_archive, marker_coordinate["archive_sha256"])
        if (
            marker["release_run"] != release_run
            or marker["candidate"] != candidate
            or marker["version"] != release["version"]
            or marker["tag"] != release["tag"]
        ):
            raise ContractError("v3 marker does not match the Release run, candidate, and version")
    publisher = doc["publisher_evidence"]
    if (publisher is None) != (publisher_raw is None):
        raise ContractError("v3 publisher result and its authenticated artifact must be paired")
    if publisher_raw is not None:
        if sha256_bytes(publisher_raw) != publisher["result_sha256"]:
            raise ContractError("v3 publisher result bytes do not match the authenticated digest")
        terminal = build_publisher_result(parse_json(publisher_raw, "publisher result", max_bytes=16 * 1024 * 1024))
        if (
            terminal["release_run"] != release_run
            or terminal["candidate"] != candidate
            or any(terminal[field] != release[field] for field in ("publication_started", "published", "github_release_id"))
            or any(terminal[field] != doc[field] for field in ("prepublication_denial", "manifest", "attestation", "assets"))
        ):
            raise ContractError("v3 publisher result does not match the authenticated Release or terminal projection")
    elif (
        any(doc[field] for field in ("manifest", "attestation", "assets", "prepublication_denial"))
        or release["github_release_id"] is not None
        or release["published"]
    ):
        raise ContractError("v3 cannot report publisher evidence without an authenticated publisher result")
    return {
        "release-verification-handoff.json": canonical_bytes(doc),
        "dependency-release-handoff.json": ci_raw,
    }
