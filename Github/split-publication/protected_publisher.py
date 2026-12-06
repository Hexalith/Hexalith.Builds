"""Fixed protected publication roles. The only writer consumes verified bytes."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

import attestation
import cryptographic_attestation
import graph
import handoff
import manifest
import publication
from archive_scan import scan_archive
from canonical import (
    ContractError,
    FALLBACK_INVALIDATION_FILES,
    canonical_bytes,
    canonical_digest,
    expect_commit,
    expect_identity,
    expect_members,
    expect_safe_integer,
    expect_sha256,
    sha256_bytes,
)
from descriptor import (
    BUILDS_REPOSITORY,
    FRONTCOMPOSER_PUBLISH_WORKFLOW,
    FRONTCOMPOSER_RELEASE_WORKFLOW,
    FRONTCOMPOSER_REPOSITORY,
    validate_ci_run_coordinate,
    validate_descriptor,
    validate_inner_packages,
    validate_policy_projection,
    validate_quality_run,
)

GITHUB_ROOT = Path(__file__).resolve().parents[1]
PUBLISHER_PATH = "Github/publish-domain-release"
DESCRIPTOR_NAME = "publication-candidate.json"
RESULT_NAME = "publisher-result.json"
MARKER_NAME = handoff.PUBLICATION_STARTED_NAME
CI_NAME = "dependency-release-handoff.json"
MAX_JSON = 16 * 1024 * 1024


@dataclass(frozen=True)
class ReleaseRun:
    """Authenticated GitHub runner context, separate from candidate and policy."""

    candidate: str
    run_id: int
    run_attempt: int

    def coordinate(self) -> dict[str, Any]:
        return {
            "repository": FRONTCOMPOSER_REPOSITORY,
            "workflow_path": FRONTCOMPOSER_RELEASE_WORKFLOW,
            "run_id": expect_safe_integer(self.run_id, "Release run id", minimum=1),
            "run_attempt": expect_safe_integer(self.run_attempt, "Release attempt", minimum=1),
        }

    @classmethod
    def from_runner(cls, environment: Mapping[str, str]) -> ReleaseRun:
        if (
            environment.get("GITHUB_SERVER_URL") != "https://github.com"
            or environment.get("GITHUB_REPOSITORY") != cryptographic_attestation.FRONTCOMPOSER_SLUG
            or environment.get("GITHUB_WORKFLOW_REF") != manifest.FRONTCOMPOSER_WORKFLOW_REF
            or environment.get("GITHUB_REF") != attestation.MAIN_REF
            or environment.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
        ):
            raise ContractError("fixed publication requires the FrontComposer Release dispatch on main")
        numbers = []
        for name in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"):
            value = environment.get(name, "")
            if not value.isascii() or not value.isdecimal() or value.startswith("0") or len(value) > 16:
                raise ContractError(f"{name} must be a positive GitHub identifier")
            numbers.append(expect_safe_integer(int(value), name, minimum=1))
        return cls(expect_commit(environment.get("GITHUB_SHA"), "Release candidate"), *numbers)

    def artifact_name(self, prefix: str) -> str:
        return f"{prefix}-{self.run_id}-{self.run_attempt}"


@dataclass(frozen=True)
class Snapshot:
    """One bounded verification of the producer files. No directory is trusted."""

    archive: bytes
    members: Mapping[str, bytes]
    descriptor: dict[str, Any]
    ci_raw: bytes
    ci: dict[str, Any]
    policy: dict[str, Any]
    package_rows: list[dict[str, Any]]


def verify_publication_candidate(
    *,
    run: ReleaseRun,
    archive: bytes,
    archive_sha256: str,
    ci_raw: bytes,
    ci_sha256: str,
    ci_run: dict[str, Any],
    quality_run: dict[str, Any],
    policy_projection: dict[str, Any],
    policy_raw: bytes,
) -> Snapshot:
    """Bind the byte snapshot to independent Release, CI, quality and policy inputs."""

    if any(type(payload) is not bytes for payload in (archive, ci_raw, policy_raw)):
        raise ContractError("authenticated inputs must be immutable raw bytes")
    if sha256_bytes(archive) != expect_sha256(archive_sha256, "authenticated archive digest"):
        raise ContractError("publication candidate archive does not match the authenticated upload digest")
    members = {member.name: member.payload for member in scan_archive(archive)}
    if DESCRIPTOR_NAME not in members:
        raise ContractError("publication archive has no publication-candidate.json")
    descriptor = validate_descriptor(attestation.load_json_object(members[DESCRIPTOR_NAME], "publication candidate"), members)
    ci = handoff.authenticate_ci_handoff(ci_raw, ci_sha256, ci_run, candidate=run.candidate)
    selected_ci = validate_ci_run_coordinate(ci_run)
    expected_policy = validate_policy_projection(policy_projection)
    if sha256_bytes(policy_raw) != expected_policy["sha256"]:
        raise ContractError("raw prior-base policy does not match its independently selected digest")
    if (
        descriptor["candidate"] != run.candidate
        or descriptor["release_run"] != run.coordinate()
        or descriptor["ci_run"] != selected_ci
        or descriptor["ci_handoff_sha256"] != ci["evidence_sha256"]
        or descriptor["quality_run"] != validate_quality_run(quality_run, candidate=run.candidate)
        or descriptor["dependency_policy"] != expected_policy
        or ci["dependency_policy"] != expected_policy
    ):
        raise ContractError("publication descriptor does not match the authenticated run and prior-base policy bindings")
    policy = attestation.load_json_object(policy_raw, "prior-base policy")
    rows = validate_inner_packages(descriptor, members, release_package_ids=_package_ids(policy))
    return Snapshot(archive, MappingProxyType(members), descriptor, ci_raw, ci, policy, rows)


def _package_ids(policy: dict[str, Any]) -> list[str]:
    ids = policy.get("release_package_ids")
    if (
        not isinstance(ids, list)
        or not ids
        or any(not isinstance(item, str) or not item or not item.isascii() for item in ids)
        or ids != sorted(ids)
        or len({item.lower() for item in ids}) != len(ids)
    ):
        raise ContractError("prior-base policy release_package_ids must be nonempty, sorted and unique")
    return ids


def helper_identity() -> dict[str, str]:
    """The AD-17 manifest identifies the fixed publisher directory only."""

    return {
        "version": attestation.HELPER_VERSION,
        "content_sha256": manifest.compute_helper_content_sha256(
            GITHUB_ROOT / "publish-domain-release", PUBLISHER_PATH
        ),
    }


@dataclass(frozen=True)
class MarkerReceipt:
    """Acknowledgment from the protected artifact service, not a local file write."""

    release_run: dict[str, Any]
    name: str
    artifact_id: int
    archive_sha256: str
    marker_sha256: str

    def verify(self, run: ReleaseRun, marker: bytes) -> None:
        if (
            handoff._validate_release_run_coordinate(self.release_run, "marker receipt Release") != run.coordinate()
            or self.name != run.artifact_name("publication-started")
            or expect_sha256(self.marker_sha256, "marker receipt payload digest") != sha256_bytes(marker)
        ):
            raise ContractError("marker upload receipt does not acknowledge the exact Release attempt and bytes")
        expect_safe_integer(self.artifact_id, "marker artifact ID", minimum=1)
        expect_sha256(self.archive_sha256, "marker artifact archive digest")


@dataclass(frozen=True)
class PublisherPorts:
    """Trusted service adapters. Marker upload must be atomic, create-only and verified."""

    object_reader: graph.ObjectReader
    list_run_artifacts: Callable[[ReleaseRun], list[dict[str, Any]]]
    exchange: Callable[[str], str]
    transport: publication.Transport
    upload_marker: Callable[[str, bytes], MarkerReceipt]
    terminal: Callable[[str, Mapping[str, bytes]], None]


def _policy_evaluator(
    snapshot: Snapshot,
    policy: dict[str, Any],
    fingerprints: dict[str, Any],
    builds_execution_sha: str,
) -> dict[str, Any]:
    caller = snapshot.descriptor["evaluator"]["caller"]
    reusable = snapshot.descriptor["evaluator"]["reusable"]
    if (
        caller["workflow_path"] != FRONTCOMPOSER_RELEASE_WORKFLOW
        or reusable["workflow_path"] != FRONTCOMPOSER_PUBLISH_WORKFLOW
        or caller["blob_sha256"] != fingerprints[FRONTCOMPOSER_RELEASE_WORKFLOW]
        or reusable["blob_sha256"] != fingerprints[FRONTCOMPOSER_PUBLISH_WORKFLOW]
    ):
        raise ContractError("publication evaluator does not match the independently read same-repository workflows")
    verdict = publication.verify_release_policy_blobs(
        policy=policy,
        caller_blob_sha256=caller["blob_sha256"],
        publisher_blob_sha256=reusable["blob_sha256"],
    )
    if verdict["builds_execution_sha"] != expect_commit(builds_execution_sha, "selected Builds execution SHA"):
        raise ContractError("prior-base policy does not authorize the selected Builds execution SHA")
    evaluator = snapshot.descriptor["evaluator"]
    if not any(
        item["closure_digest"] == verdict["closure_digest"]
        # Prior-base policy records the reviewed commit. The same-repository
        # runtime binds to the candidate commit with identical workflow bytes.
        and all(item["reusable"][key] == reusable[key] for key in ("repository", "workflow_path", "blob_sha256"))
        and item["actions"] == evaluator["actions"]
        for item in policy["evaluator_authorizations"]["release"]
    ):
        raise ContractError("publication evaluator action inventory differs from the authorized closure")
    publisher_actions = [
        item for item in evaluator["actions"]
        if item["repository"] == BUILDS_REPOSITORY
        and item["path"] == f"{PUBLISHER_PATH}/action.yml"
        and item["commit"] == builds_execution_sha
    ]
    if (
        len(publisher_actions) != 1
        or publisher_actions[0]["blob_sha256"]
        != sha256_bytes((GITHUB_ROOT / "publish-domain-release" / "action.yml").read_bytes())
    ):
        raise ContractError("prior-base policy does not bind the exact fixed publisher action")
    return evaluator


def _provenance(snapshot: Snapshot, evaluator: dict[str, Any], builds_execution_sha: str) -> dict[str, Any]:
    ci_run = {key: value for key, value in snapshot.ci["run"].items() if key != "candidate"}
    ci_run["head_sha"] = snapshot.ci["run"]["candidate"]
    body = {
        "ci": {"run": ci_run, "evidence_sha256": snapshot.ci["evidence_sha256"]},
        "release": {
            "caller": evaluator["caller"],
            "reusable": evaluator["reusable"],
            "builds_execution_sha": builds_execution_sha,
        },
    }
    return {**body, "definition_digest": canonical_digest(body)}


def _authorization(
    *,
    run: ReleaseRun,
    snapshot: Snapshot,
    bundle: bytes | None,
    fallback: dict[str, Any] | None,
    policy: dict[str, Any],
    approvals: dict[str, Any],
    fingerprints: dict[str, str],
    package_set: str,
    provenance: dict[str, Any],
    environment: Mapping[str, str],
) -> tuple[dict[str, Any], str, bytes]:
    if bundle is not None:
        if len(bundle) > cryptographic_attestation.MAX_BUNDLE_BYTES:
            raise ContractError("attestation bundle exceeds the size limit")
        cryptographic_attestation.verify_frontcomposer_attestation(
            bundle,
            snapshot.descriptor,
            provenance,
            builds_execution_sha=provenance["release"]["builds_execution_sha"],
            environment=environment,
            release_package_ids=_package_ids(policy),
        )
        return (
            {"status": "attested", "bundle": {"path": manifest.ATTESTED_BUNDLE, "sha256": sha256_bytes(bundle)}, "fallback": None},
            manifest.ATTESTED_BUNDLE,
            bundle,
        )
    if fallback is None:
        raise ContractError("attestation unavailable")
    fallback = expect_members(fallback, {"encoded_request", "http_date"}, "fallback evidence")
    projection = snapshot.ci["dependency_policy"]
    request = attestation.validate_fallback_request(
        attestation.decode_fallback_request(fallback["encoded_request"]),
        {
            "candidate": run.candidate,
            "ci_run": snapshot.descriptor["ci_run"],
            "actor": environment.get("GITHUB_ACTOR", ""),
            "authority": {"policy_commit": projection["commit"], "policy_sha256": projection["sha256"]},
            "fingerprints_sha256": attestation.fallback_digest(
                {
                    **{path: fingerprints[path] for path in FALLBACK_INVALIDATION_FILES},
                    "helper_version": attestation.helper_version_digest(),
                },
                package_set,
                snapshot.ci["dependency_graph"]["graph_digest"],
                projection["sha256"],
                provenance["definition_digest"],
            ),
        },
    )
    doc = attestation.authorize_fallback(
        request,
        approvals["approvals"],
        {
            "attestation_capability": policy.get("attestation_capability"),
            "http_date": fallback["http_date"],
            "environment_response": approvals["environment_response"],
            "branch_policies": approvals["branch_policies"],
            "release_owner_logins": policy["release_owner_logins"],
            "repository": FRONTCOMPOSER_REPOSITORY,
            "caller_workflow": FRONTCOMPOSER_RELEASE_WORKFLOW,
            "run_id": run.run_id,
            "run_attempt": run.run_attempt,
            "dispatching_actor": environment.get("GITHUB_ACTOR", ""),
            "triggering_actor": environment.get("GITHUB_TRIGGERING_ACTOR", ""),
        },
    )
    raw = canonical_bytes(doc)
    return (
        {"status": "approved-unsupported", "bundle": None, "fallback": {"path": manifest.FALLBACK_RECORD, "sha256": sha256_bytes(raw)}},
        manifest.FALLBACK_RECORD,
        raw,
    )


@dataclass(frozen=True)
class PreparedPublication:
    """The exact products allowed past the authorization boundary."""

    nuget_user: str
    plan: dict[str, Any]
    notes: str
    packages: list[tuple[str, str, bytes]]
    assets: dict[str, bytes]


def new_result(run: ReleaseRun) -> dict[str, Any]:
    return {
        "schema": handoff.PUBLISHER_RESULT_SCHEMA,
        "release_run": run.coordinate(),
        "candidate": run.candidate,
        "prepublication_denial": "classification-blocked",
        "publication_started": False,
        "published": False,
        "github_release_id": None,
        "manifest": None,
        "attestation": None,
        "assets": [],
    }


def prepare_publication(
    *,
    run: ReleaseRun,
    read_candidate: Callable[[], dict[str, Any]],
    publish_gate: str | None,
    builds_execution_sha: str,
    read_approvals: Callable[[], dict[str, Any]],
    read_authorization: Callable[[], tuple[bytes | None, dict[str, Any] | None]],
    definition_fingerprints: Callable[[], dict[str, str]],
    environment: Mapping[str, str],
    now: Callable[[], str],
    object_reader: graph.ObjectReader,
    list_run_artifacts: Callable[[ReleaseRun], list[dict[str, Any]]],
    record: dict[str, Any],
    evidence: dict[str, bytes],
) -> PreparedPublication:
    """Verify exact inputs, seal, and authorize once before any exchange."""

    coordinate = run.coordinate()
    if not publication.gate_allows(publish_gate):
        record["prepublication_denial"] = None
        raise ContractError("publication gate is not exactly true")
    if run.run_attempt != 1:
        raise ContractError("governed Release attempts require run_attempt == 1 before publication")
    snapshot = verify_publication_candidate(run=run, **read_candidate())
    plan = snapshot.descriptor["release_plan"]
    if plan is None:
        record["prepublication_denial"] = None
        raise ContractError("publication candidate has no release plan")
    policy = snapshot.policy
    fingerprints = manifest.validate_release_definition_fingerprints(definition_fingerprints())
    evaluator = _policy_evaluator(snapshot, policy, fingerprints, builds_execution_sha)
    snapshot_rows = snapshot.package_rows
    provenance = _provenance(snapshot, evaluator, builds_execution_sha)

    approvals = expect_members(
        read_approvals(),
        {"release_run", "environment_response", "branch_policies", "approvals", "workflow_nuget_user"},
        "approval evidence",
    )
    if handoff._validate_release_run_coordinate(approvals["release_run"], "approval evidence Release") != coordinate:
        raise ContractError("approval evidence does not bind the current Release attempt")
    controls = publication.verify_prepublication_controls(
        run_attempt=run.run_attempt,
        run_id=run.run_id,
        environment_response=approvals["environment_response"],
        branch_policies=approvals["branch_policies"],
        approvals=approvals["approvals"],
        release_owner_logins=policy.get("release_owner_logins"),
        dispatching_actor=environment.get("GITHUB_ACTOR", ""),
        triggering_actor=environment.get("GITHUB_TRIGGERING_ACTOR", ""),
        policy_nuget_user=policy.get("nuget_user"),
        workflow_nuget_user=approvals["workflow_nuget_user"],
        run_artifacts=list_run_artifacts(run),
    )

    record["prepublication_denial"] = "live-verification-failed"
    trusted = {expect_identity(row["identity"], "prior-base trusted identity") for row in policy["trusted_identities"]}
    dependency_graph = graph.verify_live(
        object_reader, snapshot.ci["dependency_graph"], trusted, policy=policy
    )
    bundle, fallback = read_authorization()
    record["prepublication_denial"] = "fallback-not-authorized" if bundle is None and fallback is not None else "attestation-unavailable"
    helper = helper_identity()
    package_set = fingerprints["eng/release-package-inventory.json"]
    auth, auth_name, auth_raw = _authorization(
        run=run, snapshot=snapshot, bundle=bundle, fallback=fallback, policy=policy, approvals=approvals,
        fingerprints=fingerprints, package_set=package_set, provenance=provenance,
        environment=environment,
    )
    record["attestation"] = auth
    evidence[auth_name] = auth_raw

    record["prepublication_denial"] = "manifest-invalid"
    ev = snapshot.descriptor["evidence_files"]
    sealed = manifest.seal_manifest(
        commit_sha=run.candidate,
        tag=plan["tag"],
        run_id=run.run_id,
        workflow_ref=manifest.FRONTCOMPOSER_WORKFLOW_REF,
        sbom_hash=sha256_bytes(snapshot.members[ev["sbom"]]),
        benchmark_summary_hash=sha256_bytes(snapshot.members[ev["benchmark_summary"]]),
        packages=[
            {
                "package_id": row["package_id"], "version": row["version"], "commit_sha": run.candidate,
                "artifact_path": row["artifact_path"], "checksum": row["checksum"],
                "symbol_artifact": row["symbol_artifact"], "symbol_checksum": row["symbol_checksum"],
                "sbom_component": row["package_id"], "attestation_status": auth["status"], "publish_status": "pending",
            } for row in snapshot_rows
        ],
        release_definition_fingerprints=fingerprints,
        package_set_fingerprint=package_set,
        helper_version=helper,
        dependency_graph=dependency_graph,
        dependency_policy=snapshot.ci["dependency_policy"],
        quality_run=snapshot.descriptor["quality_run"],
        attestation=auth,
        workflow_provenance=provenance,
        sealed_at=now(),
    )
    manifest_raw = canonical_bytes(sealed)
    verified = manifest.verify_manifest(attestation.load_json_object(manifest_raw, "sealed manifest"), run.candidate)
    record["manifest"] = {
        "schema": manifest.MANIFEST_SCHEMA, "path": manifest.MANIFEST_PATH,
        "sha256": sha256_bytes(manifest_raw), "seal": verified["seal"]["hash"],
    }
    evidence[manifest.MANIFEST_PATH] = manifest_raw

    record["prepublication_denial"] = "classification-blocked"
    diagnostic = snapshot.members.get("evidence/early-denial.json")
    verdict = publication.classify({
        "publish_gate": publish_gate, "release_plan": plan, "attestation_verified": True,
        "manifest_verified": True, "live_verified": True, "bindings_verified": True, "archive_verified": True,
        "builder_authorizes": diagnostic is not None and b'"authorizes":true' in diagnostic.replace(b" ", b""),
    })
    if not verdict["publish_authorized"]:
        raise ContractError("protected publication was not authorized")
    publish_plan = publication.publish_plan(snapshot.descriptor, auth_name)
    assets = {
        row["asset_name"]: snapshot.members[row["path"]]
        for row in snapshot.descriptor["files"] if row["asset_name"] is not None
    }
    assets.update({
        run.artifact_name("publication-candidate") + ".zip": snapshot.archive,
        DESCRIPTOR_NAME: snapshot.members[DESCRIPTOR_NAME],
        CI_NAME: snapshot.ci_raw,
        manifest.MANIFEST_PATH: manifest_raw,
        auth_name: auth_raw,
    })
    if sorted(assets) != publish_plan["assets"]:
        raise ContractError("publication asset names do not match the authorized plan")
    packages = [
        (row["package_id"], row["asset_name"], snapshot.members[row["artifact_path"]]) for row in snapshot_rows
    ]
    notes = snapshot.members[plan["release_notes_path"]].decode("utf-8")

    record["prepublication_denial"] = None
    return PreparedPublication(controls["nuget_user"], publish_plan, notes, packages, assets)


def marker_bytes(run: ReleaseRun, plan: dict[str, Any], now: str) -> bytes:
    return canonical_bytes(handoff.build_publication_started({
        "schema": handoff.PUBLICATION_STARTED_SCHEMA,
        "release_run": run.coordinate(),
        "candidate": run.candidate,
        "version": plan["version"],
        "tag": plan["tag"],
        "started_at": now,
    }))


def usable_key(key: str | None) -> str:
    if not isinstance(key, str) or not key or not key.isascii() or any(not 33 <= ord(char) <= 126 for char in key):
        raise ContractError("credential exchange did not return a usable temporary key")
    return key


def record_success(record: dict[str, Any], prepared: PreparedPublication) -> None:
    record["published"] = True
    record["assets"] = [
        {"name": name, "sha256": sha256_bytes(payload), "size": len(payload)}
        for name, payload in sorted(prepared.assets.items())
    ]


def publish_domain_release(
    *,
    run: ReleaseRun,
    read_candidate: Callable[[], dict[str, Any]],
    publish_gate: str | None,
    builds_execution_sha: str,
    read_approvals: Callable[[], dict[str, Any]],
    read_authorization: Callable[[], tuple[bytes | None, dict[str, Any] | None]],
    definition_fingerprints: Callable[[], dict[str, str]],
    environment: Mapping[str, str],
    token: str,
    now: Callable[[], str],
    ports: PublisherPorts,
) -> dict[str, Any]:
    """Verify, seal, authorize, exchange, recheck, acknowledge, then write."""

    record = new_result(run)
    evidence: dict[str, bytes] = {}

    def finalize() -> dict[str, Any]:
        terminal = handoff.build_publisher_result(record)
        ports.terminal(run.artifact_name("release-publisher-evidence"), MappingProxyType({**evidence, RESULT_NAME: canonical_bytes(terminal)}))
        return terminal

    try:
        prepared = prepare_publication(
            run=run, read_candidate=read_candidate, publish_gate=publish_gate,
            builds_execution_sha=builds_execution_sha, read_approvals=read_approvals,
            read_authorization=read_authorization, definition_fingerprints=definition_fingerprints,
            environment=environment, now=now, object_reader=ports.object_reader,
            list_run_artifacts=ports.list_run_artifacts, record=record, evidence=evidence,
        )
        key = usable_key(ports.exchange(prepared.nuget_user))
        destinations = publication.probe_publication(
            transport=ports.transport, token=token, repository_slug=cryptographic_attestation.FRONTCOMPOSER_SLUG,
            plan=prepared.plan, packages=prepared.packages, include_drafts=True,
        )
        marker = marker_bytes(run, prepared.plan, now())
        receipt = ports.upload_marker(run.artifact_name("publication-started"), marker)
        if not isinstance(receipt, MarkerReceipt):
            raise ContractError("marker upload did not return an authenticated receipt")
        receipt.verify(run, marker)
        record["publication_started"] = True
        record["prepublication_denial"] = None
        publication.write_publication(
            transport=ports.transport, token=token, nuget_api_key=key,
            repository_slug=cryptographic_attestation.FRONTCOMPOSER_SLUG,
            candidate=run.candidate, plan=prepared.plan, notes=prepared.notes,
            packages=prepared.packages, assets=sorted(prepared.assets.items()), destinations=destinations,
            fixed_release_record=lambda release_id: record.update(github_release_id=release_id),
        )
        record_success(record, prepared)
    except Exception as error:
        try:
            finalize()
        except Exception:
            error.add_note("Terminal publisher evidence sink also failed.")
        raise
    return finalize()
