"""Attestation subject binding, live actions/attest statement checks, and run-bound fallback authorization."""

from __future__ import annotations

import base64
from typing import Any

from canonical import (
    ContractError,
    FALLBACK_INVALIDATION_FILES,
    RELEASE_DEFINITION_FILES,
    canonical_bytes,
    canonical_digest,
    expect_commit,
    expect_identity,
    expect_login,
    expect_members,
    expect_path,
    expect_safe_integer,
    expect_sha256,
    expect_string,
    expect_timestamp,
    parse_http_date,
    parse_json,
    sha256_bytes,
)
from descriptor import BUILDS_RELEASE_WORKFLOW, BUILDS_REPOSITORY
from manifest import validate_workflow_provenance


FALLBACK_REQUEST_SCHEMA = "hexalith.attestation-fallback-request.v1"
FALLBACK_AUTHORIZATION_SCHEMA = "hexalith.attestation-fallback-authorization.v3"
STATEMENT_TYPE = "https://in-toto.io/Statement/v1"
PREDICATE_TYPE = "https://slsa.dev/provenance/v1"
BUILD_TYPE = "https://actions.github.io/buildtypes/workflow/v1"
TOKEN_ISSUER = "https://token.actions.githubusercontent.com"
RUNNER_BUILDER_ID = "https://github.com/actions/runner/github-hosted"
MAIN_REF = "refs/heads/main"
BUILDS_SIGNER = f"https://github.com/Hexalith/Hexalith.Builds/{BUILDS_RELEASE_WORKFLOW}"
DEFINITION_FILES = FALLBACK_INVALIDATION_FILES
HELPER_VERSION = "1.2.0"


def helper_version_digest() -> str:
    """Return the SHA-256 of this publisher helper's version string."""

    return sha256_bytes(HELPER_VERSION.encode("utf-8"))


def subject_checksums(packages: list[tuple[str, str]]) -> bytes:
    """Return the ordinally sorted shasum file (<sha256>  <asset_name>) for package pairs."""

    rows = []
    for name, digest in packages:
        expect_string(name, "package asset name")
        expect_sha256(digest, "package digest")
        rows.append((name, digest))
    rows.sort()
    lowered = [name.lower() for name, _digest in rows]
    if len(lowered) != len(set(lowered)):
        raise ContractError("attestation subjects contain duplicate package asset names")
    return "".join(f"{digest}  {name}\n" for name, digest in rows).encode("ascii")


def _pae(payload_type: bytes, payload: bytes) -> bytes:
    return b"DSSEv1 " + str(len(payload_type)).encode("ascii") + b" " + payload_type + b" " + str(len(payload)).encode("ascii") + b" " + payload


def _expected_signer(
    expected: dict[str, Any], workflow_provenance: dict[str, Any] | None
) -> tuple[str, str, bool]:
    if workflow_provenance is None:
        return BUILDS_SIGNER, expected["builds_sha"], False

    release = validate_workflow_provenance(workflow_provenance, expected["candidate"])["release"]
    caller = release["caller"]
    if (
        caller["repository"] != f"github.com/{expected['repository_slug'].lower()}"
        or caller["workflow_path"] != expected["caller_workflow"]
        or caller["commit"] != expected["candidate"]
        or release["builds_execution_sha"] != expected["builds_sha"]
    ):
        raise ContractError("attestation workflow provenance does not match the authenticated release")
    reusable = release["reusable"]
    if reusable["repository"] == BUILDS_REPOSITORY:
        return BUILDS_SIGNER, reusable["commit"], False
    signer = f"https://github.com/{expected['repository_slug']}/{reusable['workflow_path']}"
    return signer, reusable["commit"], True


def _expect_decimal_id_string(value: Any, context: str) -> str:
    text = expect_string(value, context)
    if not text or not text.isascii() or not text.isdecimal() or text[0] == "0":
        raise ContractError(f"{context} must be a positive decimal string")
    expect_safe_integer(int(text), context, minimum=1)
    return text


def validate_statement(
    statement: dict[str, Any],
    expected: dict[str, Any],
    *,
    workflow_provenance: dict[str, Any] | None = None,
    verified_certificate_extensions: dict[str, str] | None = None,
) -> None:
    """Check the live actions/attest GitHub build predicate against the authenticated release attempt."""

    document = expect_members(
        statement,
        {"_type", "subject", "predicateType", "predicate"},
        "attestation statement",
    )
    if document["_type"] != STATEMENT_TYPE or document["predicateType"] != PREDICATE_TYPE:
        raise ContractError("attestation statement type is not an in-toto SLSA provenance statement")
    subjects = document["subject"]
    if not isinstance(subjects, list):
        raise ContractError("attestation subjects must be an array")
    normalized = []
    for index, subject in enumerate(subjects):
        row = expect_members(subject, {"name", "digest"}, f"attestation subject[{index}]")
        digest = expect_members(row["digest"], {"sha256"}, f"attestation subject[{index}] digest")
        normalized.append(
            {
                "name": expect_string(row["name"], f"attestation subject[{index}] name"),
                "digest": {"sha256": expect_sha256(digest["sha256"], f"attestation subject[{index}] sha256")},
            }
        )
    expected_subjects = [
        {"name": name, "digest": {"sha256": digest}}
        for name, digest in sorted(expected["packages"])
    ]
    if normalized != expected_subjects:
        raise ContractError("attestation subjects are not the authenticated package set")
    predicate = expect_members(
        document["predicate"],
        {"buildDefinition", "runDetails"},
        "attestation predicate",
    )
    build = expect_members(
        predicate["buildDefinition"],
        {"buildType", "externalParameters", "internalParameters", "resolvedDependencies"},
        "build definition",
    )
    if build["buildType"] != BUILD_TYPE:
        raise ContractError("attestation build type is not the GitHub workflow build type")
    external = build["externalParameters"]
    if not isinstance(external, dict) or not set(external).issubset({"workflow", "inputs"}) or "workflow" not in external:
        raise ContractError("attestation externalParameters must contain only workflow and optional inputs")
    wf_raw = external["workflow"]
    if not isinstance(wf_raw, dict) or not set(wf_raw).issubset({"repository", "ref", "path", "inputs"}):
        raise ContractError("attestation workflow parameters contain unexpected members")
    for req_key in ("repository", "ref", "path"):
        if req_key not in wf_raw:
            raise ContractError(f"attestation workflow parameters missing {req_key}")
    repository_url = f"https://github.com/{expected['repository_slug']}"
    if (
        wf_raw["repository"] != repository_url
        or wf_raw["ref"] != MAIN_REF
        or wf_raw["path"] != expected["caller_workflow"]
    ):
        raise ContractError("attestation workflow parameters do not match the authenticated caller")
    internal = expect_members(build["internalParameters"], {"github"}, "attestation internal parameters")
    github = expect_members(
        internal["github"],
        {"event_name", "repository_id", "repository_owner_id", "runner_environment"},
        "attestation github parameters",
    )
    expected_repo_id = str(expect_safe_integer(int(expected["repository_id"]), "expected repository id", minimum=1))
    expected_owner_id = str(expect_safe_integer(int(expected["owner_id"]), "expected owner id", minimum=1))
    if (
        github["event_name"] != "workflow_dispatch"
        or github["runner_environment"] != "github-hosted"
        or _expect_decimal_id_string(github["repository_id"], "repository id") != expected_repo_id
        or _expect_decimal_id_string(github["repository_owner_id"], "repository owner id") != expected_owner_id
    ):
        raise ContractError("attestation GitHub parameters do not match the authenticated run")
    dependencies = build["resolvedDependencies"]
    expected_dependency = {
        "uri": f"git+{repository_url}@{MAIN_REF}",
        "digest": {"gitCommit": expected["candidate"]},
    }
    if dependencies != [expected_dependency]:
        raise ContractError("attestation resolved dependency is not the authenticated candidate")
    run_details = expect_members(predicate["runDetails"], {"builder", "metadata"}, "attestation run details")
    builder = expect_members(run_details["builder"], {"id"}, "attestation builder")
    signer, signer_sha, same_repository = _expected_signer(expected, workflow_provenance)
    if same_repository:
        if builder["id"] != RUNNER_BUILDER_ID:
            raise ContractError("attestation builder id must be the GitHub-hosted runner URI")
        if verified_certificate_extensions is None:
            raise ContractError("attestation requires a cryptographically verified signer certificate for the same-repository workflow")
    else:
        if builder["id"] not in (f"{signer}@{signer_sha}", RUNNER_BUILDER_ID):
            raise ContractError("attestation builder id is not the selected reusable commit or GitHub-hosted runner URI")
    if verified_certificate_extensions is not None:
        _require_certificate_identity(verified_certificate_extensions, expected, signer, signer_sha, same_repository)
    metadata = expect_members(run_details["metadata"], {"invocationId"}, "attestation metadata")
    if metadata["invocationId"] != _invocation_uri(expected):
        raise ContractError("attestation invocation id is not the current Release attempt")


def _invocation_uri(expected: dict[str, Any]) -> str:
    return (
        f"https://github.com/{expected['repository_slug']}/actions/runs/"
        f"{expected['run_id']}/attempts/{expected['run_attempt']}"
    )


def certificate_identity(
    extensions: dict[str, str], expected: dict[str, Any], *, workflow_provenance: dict[str, Any] | None = None
) -> None:
    """Check identity extensions from the cryptographically verified Fulcio certificate."""

    signer, signer_sha, same_repository = _expected_signer(expected, workflow_provenance)
    _require_certificate_identity(extensions, expected, signer, signer_sha, same_repository)


def _require_certificate_identity(
    extensions: dict[str, str], expected: dict[str, Any], signer: str, signer_sha: str, same_repository: bool
) -> None:
    required = {
        "1.3.6.1.4.1.57264.1.8": TOKEN_ISSUER,
        "1.3.6.1.4.1.57264.1.10": signer_sha,
        "1.3.6.1.4.1.57264.1.11": "github-hosted",
        "1.3.6.1.4.1.57264.1.12": f"https://github.com/{expected['repository_slug']}",
        "1.3.6.1.4.1.57264.1.13": expected["candidate"],
        "1.3.6.1.4.1.57264.1.14": MAIN_REF,
    }
    if same_repository:
        required.update({
            "1.3.6.1.4.1.57264.1.15": str(expected["repository_id"]),
            "1.3.6.1.4.1.57264.1.17": str(expected["owner_id"]),
            "1.3.6.1.4.1.57264.1.21": _invocation_uri(expected),
        })
    for oid, value in required.items():
        if extensions.get(oid) != value:
            raise ContractError(f"attestation certificate extension {oid} does not match the authenticated attempt")
    if same_repository:
        if extensions.get("1.3.6.1.4.1.57264.1.9") not in (
            f"{signer}@{signer_sha}",
            f"{signer}@{MAIN_REF}",
        ):
            raise ContractError("attestation certificate build signer URI does not match the authenticated workflow")
        caller_uri = f"https://github.com/{expected['repository_slug']}/{expected['caller_workflow']}"
        if extensions.get("1.3.6.1.4.1.57264.1.18") not in (
            f"{caller_uri}@{MAIN_REF}",
            f"{caller_uri}@{expected['candidate']}",
        ):
            raise ContractError("attestation certificate build config URI (OID .1.18) does not match the authenticated caller workflow")


def decode_statement(bundle: dict[str, Any]) -> tuple[bytes, bytes, dict[str, Any]]:
    """Decode a Sigstore bundle payload and signature for separate cryptographic verification."""

    envelope = bundle.get("dsseEnvelope")
    if not isinstance(envelope, dict):
        raise ContractError("attestation bundle has no DSSE envelope")
    try:
        payload = base64.b64decode(envelope["payload"], validate=True)
        signature = base64.b64decode(envelope["signatures"][0]["sig"], validate=True)
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise ContractError("attestation bundle payload or signature is not canonical base64") from error
    statement = parse_json(payload, "attestation statement", max_bytes=1024 * 1024)
    if not isinstance(statement, dict):
        raise ContractError("attestation statement must be a JSON object")
    return payload, signature, statement


def preauthentication_encoding(payload: bytes) -> bytes:
    """Return the DSSE v1 pre-authentication encoding of an in-toto payload."""

    return _pae(b"application/vnd.in-toto+json", payload)


def validate_fallback_request(value: Any, expected: dict[str, Any]) -> dict[str, Any]:
    """Validate one unpadded canonical fallback request against the authenticated attempt."""

    request = expect_members(
        value,
        {
            "schema",
            "candidate",
            "ci_run",
            "reason",
            "requested_by",
            "created_at",
            "expires_at",
            "fingerprints_sha256",
            "authority",
        },
        "attestation fallback request",
    )
    if request["schema"] != FALLBACK_REQUEST_SCHEMA or request["reason"] != "github-attestations-unavailable":
        raise ContractError("attestation fallback request schema or reason is not closed")
    ci_run = expect_members(
        request["ci_run"],
        {"repository", "workflow_path", "run_id", "run_attempt"},
        "fallback CI run",
    )
    normalized = {
        "schema": FALLBACK_REQUEST_SCHEMA,
        "candidate": expect_commit(request["candidate"], "fallback candidate"),
        "ci_run": {
            "repository": expect_identity(ci_run["repository"], "fallback CI repository"),
            "workflow_path": expect_path(ci_run["workflow_path"], "fallback CI workflow", max_depth=16),
            "run_id": expect_safe_integer(ci_run["run_id"], "fallback CI run", minimum=1),
            "run_attempt": expect_safe_integer(ci_run["run_attempt"], "fallback CI attempt", minimum=1),
        },
        "reason": "github-attestations-unavailable",
        "requested_by": expect_login(request["requested_by"], "fallback requester"),
        "created_at": expect_timestamp(request["created_at"], "fallback created_at"),
        "expires_at": expect_timestamp(request["expires_at"], "fallback expires_at"),
        "fingerprints_sha256": expect_sha256(request["fingerprints_sha256"], "fallback fingerprints"),
        "authority": validate_authority(request["authority"]),
    }
    if normalized["candidate"] != expected["candidate"] or normalized["ci_run"] != expected["ci_run"]:
        raise ContractError("attestation fallback request does not match the authenticated CI handoff")
    if normalized["requested_by"].lower() != expect_login(expected["actor"], "expected fallback actor").lower() or normalized["authority"] != expected["authority"]:
        raise ContractError("attestation fallback request actor or policy authority does not match")
    if normalized["fingerprints_sha256"] != expected["fingerprints_sha256"]:
        raise ContractError("attestation fallback fingerprints do not match the authenticated definition")
    if normalized["expires_at"] <= normalized["created_at"]:
        raise ContractError("attestation fallback request does not expire after it was created")
    created = _timestamp_seconds(normalized["created_at"])
    expires = _timestamp_seconds(normalized["expires_at"])
    if expires - created > 24 * 60 * 60:
        raise ContractError("attestation fallback request expires more than 24 hours after creation")
    return normalized


def validate_authority(value: Any) -> dict[str, str]:
    """Validate a policy commit and raw policy digest pair."""

    authority = expect_members(value, {"policy_commit", "policy_sha256"}, "fallback authority")
    return {
        "policy_commit": expect_commit(authority["policy_commit"], "fallback policy commit"),
        "policy_sha256": expect_sha256(authority["policy_sha256"], "fallback policy sha256"),
    }


def _timestamp_seconds(value: str) -> int:
    from datetime import datetime, timezone

    parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def decode_fallback_request(encoded: str) -> Any:
    """Decode the unpadded base64url workflow input into canonical JSON."""

    if "=" in encoded or not encoded.isascii():
        raise ContractError("attestation fallback request must be unpadded base64url")
    padded = encoded + "=" * ((4 - len(encoded) % 4) % 4)
    try:
        payload = base64.urlsafe_b64decode(padded.encode("ascii"))
    except ValueError as error:
        raise ContractError("attestation fallback request is not base64url") from error
    value = parse_json(payload, "attestation fallback request", max_bytes=1024 * 1024)
    if canonical_bytes(value) != payload:
        raise ContractError("attestation fallback request is not AD-5 canonical JSON")
    return value


def fallback_digest(definition: dict[str, str], package_set: str, graph_digest: str, policy_sha256: str, workflow_digest: str) -> str:
    """Return the AD-9 fallback approval digest."""

    if set(definition) != set(FALLBACK_INVALIDATION_FILES) | {"helper_version"}:
        raise ContractError("fallback definition is not the closed fingerprint set")
    for path, digest in definition.items():
        expect_sha256(digest, path)
    return canonical_digest(
        {
            "definition": definition,
            "package_set": expect_sha256(package_set, "package set fingerprint"),
            "dependency_graph": expect_sha256(graph_digest, "fallback graph digest"),
            "dependency_policy": expect_sha256(policy_sha256, "fallback policy digest"),
            "workflow_definition": expect_sha256(workflow_digest, "fallback workflow digest"),
        }
    )


def validate_release_owner_logins(value: Any) -> list[str]:
    """Validate closed lowercase sorted unique active-policy release_owner_logins."""

    if not isinstance(value, list) or not value:
        raise ContractError("release_owner_logins must be a non-empty list")
    normalized: list[str] = []
    for index, entry in enumerate(value):
        login = expect_login(entry, f"release_owner_logins[{index}]")
        if login != login.lower():
            raise ContractError(f"release_owner_logins[{index}] must be ASCII lowercase")
        normalized.append(login)
    if normalized != sorted(normalized) or len(normalized) != len(set(normalized)):
        raise ContractError("release_owner_logins must be unique and ordinally sorted")
    return normalized


def validate_production_environment_protection(
    environment_response: dict[str, Any],
    branch_policies: list[dict[str, Any]],
    *,
    owner_count: int,
) -> dict[str, Any]:
    """Assert AD-18 compliance on sampled GET /environments/production + deployment-branch-policies."""

    if not isinstance(environment_response, dict):
        raise ContractError("sampled environments/production response must be an object")
    env_id = expect_safe_integer(environment_response.get("id"), "production environment id", minimum=1)
    if environment_response.get("name") != "production":
        raise ContractError("sampled environment name must be production")
    if environment_response.get("can_admins_bypass") is not False:
        raise ContractError("production environment must enforce can_admins_bypass == false")
    rules = environment_response.get("protection_rules")
    if not isinstance(rules, list):
        raise ContractError("production environment protection_rules is missing")
    reviewers_rule = next((rule for rule in rules if isinstance(rule, dict) and rule.get("type") == "required_reviewers"), None)
    if reviewers_rule is None:
        raise ContractError("production environment requires required_reviewers protection")
    reviewers = reviewers_rule.get("reviewers")
    if not isinstance(reviewers, list) or not reviewers:
        raise ContractError("production environment required_reviewers must be non-empty")
    prevent_self = reviewers_rule.get("prevent_self_review")
    if not isinstance(prevent_self, bool):
        raise ContractError("production environment prevent_self_review must be a boolean")
    if owner_count >= 2 and prevent_self is not True:
        raise ContractError("production environment requires prevent_self_review == true when len(release_owner_logins) >= 2")
    branch_policy = environment_response.get("deployment_branch_policy")
    if not isinstance(branch_policy, dict):
        raise ContractError("production environment deployment_branch_policy must be configured")
    if branch_policy.get("protected_branches") is not False or branch_policy.get("custom_branch_policies") is not True:
        raise ContractError("production environment must set protected_branches == false and custom_branch_policies == true")
    if not isinstance(branch_policies, list):
        raise ContractError("production deployment-branch-policies must be an array")
    projected_policies = sorted(
        (
            {"name": expect_string(p.get("name"), "branch policy name"), "type": expect_string(p.get("type"), "branch policy type")}
            for p in branch_policies
            if isinstance(p, dict)
        ),
        key=lambda row: (row["type"], row["name"]),
    )
    if projected_policies != [{"name": "main", "type": "branch"}]:
        raise ContractError("production environment must have exact single deployment policy {name: main, type: branch}")
    return {
        "environment_id": env_id,
        "name": "production",
        "can_admins_bypass": False,
        "prevent_self_review": prevent_self,
        "policies": projected_policies,
    }


def authorize_fallback(request: dict[str, Any], approvals: list[dict[str, Any]], expected: dict[str, Any]) -> dict[str, Any]:
    """Bind one approved production review comment to this Release attempt using live HTTP Date."""

    if expected["attestation_capability"] != "unsupported":
        raise ContractError("attestation fallback is unavailable while attestation capability is supported")
    if expect_safe_integer(expected["run_attempt"], "fallback release run_attempt", minimum=1) != 1:
        raise ContractError("governed Release attempts require release_run.run_attempt == 1")
    owners = validate_release_owner_logins(expected["release_owner_logins"])
    owner_set = set(owners)

    # Assert AD-18 compliance on separately sampled GET /environments/production (not /approvals rows).
    if "environment_response" in expected:
        env_checked = validate_production_environment_protection(
            expected["environment_response"],
            expected.get("branch_policies", []),
            owner_count=len(owners),
        )
        expected_env_id = env_checked["environment_id"]
    else:
        if expected.get("environment_can_admins_bypass") is not False:
            raise ContractError("sampled production environment must confirm can_admins_bypass == false")
        expected_env_id = expect_safe_integer(expected["environment_id"], "expected production environment id", minimum=1)

    request_sha = sha256_bytes(canonical_bytes(request))
    comment = f"hexalith-attestation-fallback-v1:{request_sha}:{expected['run_id']}:{expected['run_attempt']}"
    by_user_lower: dict[str, tuple[str, int]] = {}
    for row in approvals:
        if str(row.get("state", "")).lower() != "approved" or row.get("comment") != comment:
            continue
        environments = row.get("environments") or []
        if len(environments) != 1:
            raise ContractError("attestation fallback approval must name only production")
        environment = environments[0]
        if (
            environment.get("name") != "production"
            or expect_safe_integer(environment.get("id"), "production environment id", minimum=1) != expected_env_id
        ):
            raise ContractError("attestation fallback approval environment is not the protected production environment")
        user = row.get("user") or {}
        login = expect_login(user.get("login"), "fallback approver")
        user_id = expect_safe_integer(user.get("id"), "fallback approver id", minimum=1)
        lower = login.lower()
        existing = by_user_lower.get(lower)
        if existing is not None and existing != (login, user_id):
            raise ContractError("attestation fallback approval contains conflicting rows for the same user")
        by_user_lower[lower] = (login, user_id)

    unique = sorted(by_user_lower.values(), key=lambda pair: (pair[0].lower(), pair[0], pair[1]))
    if not unique:
        raise ContractError("attestation fallback approval has no unique authorized approver")
    if any(login.lower() not in owner_set for login, _user_id in unique):
        raise ContractError("attestation fallback approver is not an authorized Release Owner")
    if len(owners) >= 2:
        excluded = {request["requested_by"].lower()}
        if expected.get("dispatching_actor"):
            excluded.add(expect_login(expected["dispatching_actor"], "dispatching_actor").lower())
        if expected.get("triggering_actor"):
            excluded.add(expect_login(expected["triggering_actor"], "triggering_actor").lower())
        if not any(login.lower() not in excluded for login, _user_id in unique):
            raise ContractError("multi-owner fallback approval requires an authorized approver distinct from requester and actors")

    if "http_date" in expected:
        observed = parse_http_date(expected["http_date"], "fallback API HTTP Date")
    else:
        raise ContractError("attestation fallback authorization requires live GitHub API HTTP Date header")
    if observed < request["created_at"]:
        raise ContractError("attestation fallback approval observed_at precedes request created_at")
    if observed > request["expires_at"]:
        raise ContractError("attestation fallback approval was observed after the request expired")

    authorization = {
        "schema": FALLBACK_AUTHORIZATION_SCHEMA,
        "request": request,
        "request_sha256": request_sha,
        "release_run": {
            "repository": expected["repository"],
            "workflow_path": expected["caller_workflow"],
            "run_id": expected["run_id"],
            "run_attempt": expected["run_attempt"],
        },
        "approval": {
            "environment_id": expected_env_id,
            "environment_name": "production",
            "state": "approved",
            "comment": comment,
            "approvers": [{"login": login, "user_id": user_id} for login, user_id in unique],
            "observed_at": observed,
        },
    }
    parse_json(canonical_bytes(authorization), "fallback authorization", max_bytes=1024 * 1024)
    return authorization


def load_json_object(payload: bytes, context: str) -> dict[str, Any]:
    """Parse one JSON object."""

    value = parse_json(payload, context, max_bytes=16 * 1024 * 1024)
    if not isinstance(value, dict):
        raise ContractError(f"{context} must be a JSON object")
    return value
