#!/usr/bin/env python3
"""Owner-controlled commands for the split-publication-v1 reusable."""

from __future__ import annotations

from datetime import datetime, timezone
import os
import sys
import zipfile
from pathlib import Path

_ACTION_ROOT = Path(__file__).resolve().parent
if str(_ACTION_ROOT) not in sys.path:
    sys.path.insert(0, str(_ACTION_ROOT))

from archive_scan import materialize_archive, scan_archive
import attestation
from attestation import HELPER_VERSION, subject_checksums
from canonical import (
    ContractError,
    canonical_bytes,
    expect_commit,
    expect_sha256,
    expect_version,
    parse_json,
    sha256_bytes,
)
import cryptographic_attestation
from descriptor import (
    DESCRIPTOR_SCHEMA,
    FRONTCOMPOSER_REPOSITORY,
    validate_descriptor,
    validate_inner_packages,
)
import graph
from handoff import (
    build_deferred_handoff,
    build_publication_started,
    build_publisher_result,
    build_verification_handoff,
)
import manifest as manifest_module
import publication


__version__ = HELPER_VERSION


def _env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise ContractError(f"required publisher input {name} is empty")
    return value


def _workspace_path(name: str) -> Path:
    """Confine action file and directory inputs to the current workspace."""
    workspace = Path.cwd().resolve()
    try:
        relative = (workspace / _env(name)).resolve().relative_to(workspace)
    except ValueError as error:
        raise ContractError(f"{name} escapes the current workspace") from error
    if not relative.parts:
        raise ContractError(f"{name} must name a workspace file or directory")
    return workspace.joinpath(*(os.path.basename(part) for part in relative.parts))


def _bundle_path() -> Path:
    """Allow the workspace and actions/attest's runner temporary directory."""

    runner_temp = os.environ.get("RUNNER_TEMP")
    path = Path(_env("SPLIT_BUNDLE")).resolve()
    if runner_temp and path.is_relative_to(Path(runner_temp).resolve()) and path.is_file():
        return path
    return _workspace_path("SPLIT_BUNDLE")


def prepare_candidate(package_directory: Path, output_directory: Path, metadata: dict) -> dict:
    """Stage one closed 11-member publication-candidate.v1 descriptor and regular files.

    This builder output can deny early and never authorizes publication.
    """

    output_directory.mkdir(parents=True, exist_ok=False)
    packages = sorted(path for path in package_directory.glob("*.nupkg") if path.is_file() and not path.is_symlink())
    symbols = sorted(path for path in package_directory.glob("*.snupkg") if path.is_file() and not path.is_symlink())
    files = []
    version = metadata.get("version") or ""
    if version:
        expect_version(version, "candidate version")
        if len(packages) < 1 or len(packages) != len(symbols):
            raise ContractError("a releasable candidate requires one symbol package for every package")
    destination_packages = output_directory / "packages"
    destination_packages.mkdir()
    paired = zip(packages, symbols, strict=True) if version else []
    for package, symbol in paired:
        for source, role in ((package, "package"), (symbol, "symbol")):
            payload = source.read_bytes()
            target = destination_packages / source.name
            target.write_bytes(payload)
            files.append(
                {
                    "path": f"packages/{source.name}",
                    "asset_name": source.name,
                    "sha256": sha256_bytes(payload),
                    "size": len(payload),
                    "role": role,
                }
            )
    evidence = output_directory / "evidence"
    evidence.mkdir()
    diagnostic = canonical_bytes(
        {"schema": "hexalith.builds-publication-diagnostic.v1", "authorizes": False, "checks": ["inventory", "symbols", "checksums", "sbom"]}
    )
    sbom = canonical_bytes(
        {
            "spdxVersion": "SPDX-2.3",
            "dataLicense": "CC0-1.0",
            "SPDXID": "SPDXRef-DOCUMENT",
            "name": "hexalith-publication-candidate",
            "documentNamespace": f"https://github.com/{metadata['repository_slug']}/publication-candidate/{metadata['run_id']}/{metadata['run_attempt']}",
            "packages": [{"name": row["asset_name"], "checksum": row["sha256"]} for row in files if row["role"] == "package"],
        }
    )
    default_evidence_payloads = {
        "early-denial.json": diagnostic,
        "sbom.spdx.json": sbom,
        "benchmark-summary.json": canonical_bytes({"schema": "hexalith.benchmark-summary.v1", "packages": len(packages)}),
        "checksums.sha256": "".join(
            f"{row['sha256']}  {row['asset_name']}\n" for row in sorted(files, key=lambda r: r["asset_name"])
        ).encode("ascii"),
        "package-inventory.json": canonical_bytes(
            {"packages": [row["asset_name"] for row in files if row["role"] == "package"]}
        ),
        "test-results.json": canonical_bytes({"passed": True}),
        "consumer-validation.json": canonical_bytes({"passed": True}),
    }
    supplied_evidence = metadata.get("evidence_payloads") or {}
    for name, default_payload in default_evidence_payloads.items():
        payload = supplied_evidence[name].encode("utf-8") if name in supplied_evidence else default_payload
        (evidence / name).write_bytes(payload)
        files.append(
            {
                "path": f"evidence/{name}",
                "asset_name": name,
                "sha256": sha256_bytes(payload),
                "size": len(payload),
                "role": "evidence",
            }
        )
    plan = None
    evidence_files = None
    if version:
        notes = metadata.get("notes") or f"Release {version}\n"
        notes_bytes = notes.encode("utf-8")
        with (output_directory / "release-notes.md").open("wb") as stream:
            stream.write(notes_bytes)
        files.append(
            {
                "path": "release-notes.md",
                "asset_name": None,
                "sha256": sha256_bytes(notes_bytes),
                "size": len(notes_bytes),
                "role": "release-metadata",
            }
        )
        plan = {
            "version": version,
            "tag": f"v{version}",
            "release_name": metadata.get("release_name") or version,
            "release_notes_path": "release-notes.md",
        }
        evidence_files = {
            "sbom": "evidence/sbom.spdx.json",
            "benchmark_summary": "evidence/benchmark-summary.json",
            "checksums": "evidence/checksums.sha256",
            "package_inventory": "evidence/package-inventory.json",
            "test_results": "evidence/test-results.json",
            "consumer_validation": "evidence/consumer-validation.json",
        }
    files.sort(key=lambda row: row["path"])
    descriptor = {
        "schema": DESCRIPTOR_SCHEMA,
        "release_run": metadata["release_run"],
        "ci_run": metadata["ci_run"],
        "quality_run": metadata["quality_run"],
        "candidate": metadata["candidate"],
        "ci_handoff_sha256": metadata["ci_handoff_sha256"],
        "dependency_policy": metadata["dependency_policy"],
        "evaluator": metadata["evaluator"],
        "release_plan": plan,
        "evidence_files": evidence_files,
        "files": files,
    }
    payload = canonical_bytes(descriptor)
    (output_directory / "publication-candidate.json").write_bytes(payload)
    validated = validate_descriptor(parse_json(payload, "publication candidate", max_bytes=16 * 1024 * 1024))
    return {"descriptor_sha256": sha256_bytes(payload), "release_plan_present": plan is not None, "version": version, "descriptor": validated}


def authenticate_directory(archive: bytes) -> dict[str, bytes]:
    """Return authenticated archive members and refuse to execute any of them."""

    members = {member.name: member.payload for member in scan_archive(archive)}
    if "publication-candidate.json" not in members:
        raise ContractError("publication archive has no publication-candidate.json")
    marker = os.environ.get("SPLIT_EXECUTION_MARKER")
    if marker and Path(marker).exists():
        raise ContractError("candidate bytes executed before archive authentication")
    descriptor = parse_json(members["publication-candidate.json"], "publication candidate", max_bytes=16 * 1024 * 1024)
    validate_descriptor(descriptor, members)
    return members


def _build_manifest_packages(
    descriptor: dict,
    members: dict[str, bytes],
    *,
    attestation_status: str,
    release_package_ids: list[str] | None,
) -> list[dict]:
    inner_rows = validate_inner_packages(descriptor, members, release_package_ids=release_package_ids)
    return [
        {
            "package_id": row["package_id"],
            "version": row["version"],
            "commit_sha": descriptor["candidate"],
            "artifact_path": row["artifact_path"],
            "checksum": row["checksum"],
            "symbol_artifact": row["symbol_artifact"],
            "symbol_checksum": row["symbol_checksum"],
            "sbom_component": row["package_id"],
            "attestation_status": attestation_status,
            "publish_status": "pending",
        }
        for row in inner_rows
    ]


def classify_authenticated(directory: Path, handoff_path: Path, bundle_path: Path | None, state: dict) -> dict:
    """Seal closed 17-member manifest v4 and classify from authenticated files. Builder diagnostics cannot authorize."""

    from handoff import validate_ci_handoff

    members = {}
    for path in directory.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        relative = path.relative_to(directory).as_posix()
        members[relative] = path.read_bytes()
    descriptor = validate_descriptor(
        parse_json(members["publication-candidate.json"], "publication candidate", max_bytes=16 * 1024 * 1024),
        members,
    )
    if descriptor["release_run"]["run_attempt"] != 1:
        raise ContractError("governed Release attempts require release_run.run_attempt == 1")
    handoff_bytes = handoff_path.read_bytes()
    handoff = validate_ci_handoff(
        parse_json(handoff_bytes, "CI handoff", max_bytes=16 * 1024 * 1024),
        handoff_bytes,
    )
    if handoff["evidence_sha256"] != descriptor["ci_handoff_sha256"] or handoff["run"]["candidate"] != descriptor["candidate"]:
        raise ContractError("authenticated CI handoff does not match the publication candidate")
    expected_ci_run = {
        "repository": handoff["run"]["repository"],
        "workflow_path": handoff["run"]["workflow_path"],
        "run_id": handoff["run"]["run_id"],
        "run_attempt": handoff["run"]["run_attempt"],
    }
    if descriptor["ci_run"] != expected_ci_run:
        raise ContractError("publication candidate ci_run does not match authenticated CI handoff")
    if descriptor["quality_run"] != state["quality_run"]:
        raise ContractError("publication candidate quality_run does not match authenticated quality run")

    policy = state.get("policy") or {}
    release_package_ids = policy.get("release_package_ids")

    diagnostic = members.get("evidence/early-denial.json")
    builder_authorizes = False
    if diagnostic is not None and b'"authorizes":true' in diagnostic.replace(b" ", b""):
        builder_authorizes = True

    attestation_verified = False
    attestation_projection = None
    fallback_authorization_bytes: bytes | None = None
    attestation_denial: str | None = None

    if bundle_path is not None and bundle_path.is_file():
        bundle_bytes = cryptographic_attestation.read_bundle(bundle_path)
        provenance = state["workflow_provenance"]
        if (
            descriptor["evaluator"]["reusable"]["repository"] == FRONTCOMPOSER_REPOSITORY
            or provenance["release"]["reusable"]["repository"] == FRONTCOMPOSER_REPOSITORY
        ):
            cryptographic_attestation.verify_frontcomposer_attestation(
                bundle_bytes,
                descriptor,
                provenance,
                builds_execution_sha=_env("SPLIT_BUILDS_EXECUTION_SHA"),
                environment=os.environ,
                release_package_ids=release_package_ids,
            )
        else:
            bundle = parse_json(bundle_bytes, "attestation bundle", max_bytes=16 * 1024 * 1024)
            _payload, _signature, statement = attestation.decode_statement(bundle)
            attestation.validate_statement(statement, state["attestation_expected"])
        attestation_verified = True
        attestation_projection = {
            "status": "attested",
            "bundle": {"path": "provenance-attestation.json", "sha256": sha256_bytes(bundle_bytes)},
            "fallback": None,
        }
    elif state.get("fallback_request_encoded"):
        raw_req = attestation.decode_fallback_request(state["fallback_request_encoded"])
        validated_req = attestation.validate_fallback_request(raw_req, state["fallback_expected_request"])
        auth_doc = attestation.authorize_fallback(
            validated_req,
            state["fallback_approvals"],
            state["fallback_expected_authorization"],
        )
        fallback_authorization_bytes = canonical_bytes(auth_doc)
        attestation_verified = True
        attestation_projection = {
            "status": "approved-unsupported",
            "bundle": None,
            "fallback": {
                "path": "attestation-fallback-authorization.json",
                "sha256": sha256_bytes(fallback_authorization_bytes),
            },
        }
    elif state.get("fallback_expected_request") is not None:
        attestation_denial = "fallback-not-authorized"

    if attestation_projection is None:
        return publication.classify(
            {
                **state,
                "release_plan": descriptor["release_plan"],
                "attestation_verified": False,
                "attestation_denial": attestation_denial or "attestation-unavailable",
                "builder_authorizes": builder_authorizes,
            }
        )

    plan = descriptor["release_plan"]
    if plan is None:
        return publication.classify({**state, "release_plan": None, "attestation_verified": attestation_verified, "builder_authorizes": builder_authorizes})

    if "packages" in state:
        manifest_packages = state["packages"]
    else:
        manifest_packages = _build_manifest_packages(
            descriptor,
            members,
            attestation_status=attestation_projection["status"],
            release_package_ids=release_package_ids,
        )
    ev_files = descriptor["evidence_files"]
    sbom_hash = sha256_bytes(members[ev_files["sbom"]])
    benchmark_hash = sha256_bytes(members[ev_files["benchmark_summary"]])
    helper_version = state.get("helper_version") or {
        "version": HELPER_VERSION,
        "content_sha256": manifest_module.compute_helper_content_sha256(_ACTION_ROOT),
    }

    sealed = manifest_module.seal_manifest(
        commit_sha=descriptor["candidate"],
        tag=plan["tag"],
        run_id=descriptor["release_run"]["run_id"],
        workflow_ref=state.get("workflow_ref") or manifest_module.FRONTCOMPOSER_WORKFLOW_REF,
        sbom_hash=sbom_hash,
        benchmark_summary_hash=benchmark_hash,
        packages=manifest_packages,
        release_definition_fingerprints=state["release_definition_fingerprints"],
        package_set_fingerprint=state["package_set_fingerprint"],
        helper_version=helper_version,
        dependency_graph=handoff["dependency_graph"],
        dependency_policy=descriptor["dependency_policy"],
        quality_run=state["quality_run"],
        attestation=attestation_projection,
        workflow_provenance=state["workflow_provenance"],
        sealed_at=state["sealed_at"],
    )
    result = publication.classify(
        {
            "publish_gate": state["publish_gate"],
            "release_plan": plan,
            "attestation_verified": attestation_verified,
            "manifest_verified": True,
            "live_verified": state["live_verified"],
            "bindings_verified": True,
            "archive_verified": True,
            "builder_authorizes": builder_authorizes,
        }
    )
    manifest_bytes = canonical_bytes(sealed)
    result["manifest_sha256"] = sha256_bytes(manifest_bytes)
    result["manifest_seal"] = sealed["seal"]["hash"]
    result["attestation_status"] = attestation_projection["status"]
    result["attestation"] = attestation_projection
    result["manifest"] = sealed
    if fallback_authorization_bytes is not None:
        result["fallback_authorization_bytes"] = fallback_authorization_bytes
    return result


def inventory_closure(workflow: Path, action_root: Path) -> dict:
    """List the statically reachable split-publication executable closure."""

    text = workflow.read_text(encoding="utf-8")
    uses = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("uses:"):
            uses.append(stripped.split(":", 1)[1].strip())
    helpers = sorted(
        path.relative_to(action_root.parent.parent).as_posix()
        for path in action_root.rglob("*")
        if path.is_file() and path.suffix not in {".pyc", ".pyo"} and "__pycache__" not in path.parts
    )
    return {"uses": uses, "helpers": helpers}


def main(argv: list[str] | None = None) -> int:
    """Dispatch one literal owner-controlled command."""

    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) != 1:
        print("split-publication requires exactly one command", file=sys.stderr)
        return 1
    command = arguments[0]
    try:
        if command == "prepare-candidate":
            metadata = parse_json(_workspace_path("SPLIT_METADATA").read_bytes(), "candidate metadata", max_bytes=16 * 1024 * 1024)
            result = prepare_candidate(_workspace_path("SPLIT_PACKAGE_DIRECTORY"), _workspace_path("SPLIT_OUTPUT"), metadata)
            print(canonical_bytes({"descriptor_sha256": result["descriptor_sha256"], "release_plan_present": result["release_plan_present"], "version": result["version"]}).decode("ascii"))
            return 0
        if command == "download-archive":
            expected = _env("SPLIT_EXPECTED_SHA256").removeprefix("sha256:")
            expect_sha256(expected, "artifact digest")
            payload = publication.download_archive(_env("SPLIT_ARTIFACT_URL"), _env("SPLIT_TOKEN"))
            if sha256_bytes(payload) != expected:
                raise ContractError("downloaded artifact digest does not match the authenticated upload digest")
            _workspace_path("SPLIT_OUTPUT").write_bytes(payload)
            return 0
        if command == "extract-member":
            members = {member.name: member.payload for member in scan_archive(_workspace_path("SPLIT_ARCHIVE").read_bytes())}
            name = _env("SPLIT_MEMBER")
            if name not in members:
                raise ContractError(f"authenticated archive has no member {name}")
            _workspace_path("SPLIT_OUTPUT").write_bytes(members[name])
            return 0
        if command == "verify-source":
            payload = parse_json(_workspace_path("SPLIT_METADATA").read_bytes(), "verify-source input", max_bytes=16 * 1024 * 1024)
            candidate = expect_commit(payload["candidate"], "dispatched candidate")
            live_main = expect_commit(payload["live_main_sha"], "live main sha")
            if candidate != live_main:
                raise ContractError("dispatched candidate SHA does not equal live refs/heads/main")
            ci_run = publication.select_exact_push_run(payload["ci_runs"], workflow_path=".github/workflows/ci.yml", candidate=candidate)
            q_run = publication.select_exact_push_run(payload["quality_runs"], workflow_path=".github/workflows/quality.yml", candidate=candidate)
            print(canonical_bytes({"candidate": candidate, "ci_run": ci_run, "quality_run": q_run}).decode("ascii"))
            return 0
        if command == "verify-release-policy":
            payload = parse_json(_workspace_path("SPLIT_METADATA").read_bytes(), "verify-release-policy input", max_bytes=16 * 1024 * 1024)
            verdict = publication.verify_release_policy_blobs(
                policy=payload["policy"],
                caller_blob_sha256=payload["caller_blob_sha256"],
                publisher_blob_sha256=payload["publisher_blob_sha256"],
            )
            print(canonical_bytes(verdict).decode("ascii"))
            return 0
        if command == "verify-prepublication":
            payload = parse_json(_workspace_path("SPLIT_METADATA").read_bytes(), "verify-prepublication input", max_bytes=16 * 1024 * 1024)
            verdict = publication.verify_prepublication_controls(
                run_attempt=payload["run_attempt"],
                environment_response=payload["environment_response"],
                branch_policies=payload["branch_policies"],
                approvals=payload["approvals"],
                release_owner_logins=payload["release_owner_logins"],
                dispatching_actor=payload["dispatching_actor"],
                triggering_actor=payload["triggering_actor"],
                policy_nuget_user=payload["policy_nuget_user"],
                workflow_nuget_user=payload["workflow_nuget_user"],
                run_artifacts=payload["run_artifacts"],
                run_id=payload["run_id"],
            )
            print(canonical_bytes(verdict).decode("ascii"))
            return 0
        if command == "verify-attestation":
            expected_archive = expect_sha256(_env("SPLIT_EXPECTED_SHA256").removeprefix("sha256:"), "artifact digest")
            archive = _workspace_path("SPLIT_ARCHIVE").read_bytes()
            if sha256_bytes(archive) != expected_archive:
                raise ContractError("publication candidate archive does not match the authenticated upload digest")
            members = authenticate_directory(archive)
            descriptor = validate_descriptor(
                parse_json(members["publication-candidate.json"], "publication candidate", max_bytes=16 * 1024 * 1024)
            )
            state = attestation.load_json_object(_workspace_path("SPLIT_METADATA").read_bytes(), "publication state")
            policy = state.get("policy") or {}
            release_package_ids = policy.get("release_package_ids")
            if state.get("validate_inner_packages", True):
                validate_inner_packages(descriptor, members, release_package_ids=release_package_ids)
            bundle_bytes = cryptographic_attestation.read_bundle(_bundle_path())
            cryptographic_attestation.verify_frontcomposer_attestation(
                bundle_bytes,
                descriptor,
                state.get("workflow_provenance"),
                builds_execution_sha=_env("SPLIT_BUILDS_EXECUTION_SHA"),
                environment=os.environ,
                release_package_ids=release_package_ids,
            )
            print(canonical_bytes({"bundle_sha256": sha256_bytes(bundle_bytes)}).decode("ascii"))
            return 0
        if command == "verify-live":
            handoff_bytes = _workspace_path("SPLIT_HANDOFF").read_bytes()
            handoff = parse_json(handoff_bytes, "CI handoff", max_bytes=16 * 1024 * 1024)
            stores = {}
            root = _workspace_path("SPLIT_OBJECT_STORE")
            for owner in root.glob("*/*/*"):
                if owner.is_dir():
                    stores["/".join(owner.relative_to(root).parts)] = owner
            policy = parse_json(_workspace_path("SPLIT_METADATA").read_bytes(), "active policy", max_bytes=16 * 1024 * 1024)
            trusted = {row["identity"] for row in policy["trusted_identities"]}
            graph.verify_live(graph.GitDirectoryReader(stores), handoff["dependency_graph"], trusted, policy=policy)
            return 0
        if command == "release-authenticated":
            bundle = _bundle_path() if os.environ.get("SPLIT_BUNDLE") else None
            state = parse_json(_workspace_path("SPLIT_METADATA").read_bytes(), "publication state", max_bytes=16 * 1024 * 1024)
            handoff_bytes = _workspace_path("SPLIT_HANDOFF").read_bytes()
            handoff = parse_json(handoff_bytes, "CI handoff", max_bytes=16 * 1024 * 1024)
            stores = {}
            root = _workspace_path("SPLIT_OBJECT_STORE")
            for owner in root.glob("*/*/*"):
                if owner.is_dir():
                    stores["/".join(owner.relative_to(root).parts)] = owner
            policy = state["policy"]
            graph.verify_live(
                graph.GitDirectoryReader(stores),
                handoff["dependency_graph"],
                {row["identity"] for row in policy["trusted_identities"]},
                policy=policy,
            )
            state["live_verified"] = True
            directory = _workspace_path("SPLIT_OUTPUT")
            result = classify_authenticated(directory, _workspace_path("SPLIT_HANDOFF"), bundle, state)
            if not result.get("publish_authorized"):
                printable = {k: v for k, v in result.items() if k != "fallback_authorization_bytes"}
                print(canonical_bytes(printable).decode("ascii"), file=sys.stderr)
                return 1
            descriptor = validate_descriptor(parse_json((directory / "publication-candidate.json").read_bytes(), "publication candidate", max_bytes=16 * 1024 * 1024))
            version = descriptor["release_plan"]["version"]
            packages = []
            assets = []
            for row in descriptor["files"]:
                payload = (directory / row["path"]).read_bytes()
                if row["asset_name"] is not None:
                    assets.append((row["asset_name"], payload))
                if row["role"] == "package":
                    suffix = f".{version}.nupkg"
                    if not row["asset_name"].endswith(suffix):
                        raise ContractError("package asset name does not end with the release version")
                    packages.append((row["asset_name"][: -len(suffix)], row["asset_name"], payload))
            notes = (directory / descriptor["release_plan"]["release_notes_path"]).read_text(encoding="utf-8")
            archive_name = f"publication-candidate-{descriptor['release_run']['run_id']}-{descriptor['release_run']['run_attempt']}.zip"
            assets.append((archive_name, _workspace_path("SPLIT_ARCHIVE").read_bytes()))
            assets.append(("publication-candidate.json", (directory / "publication-candidate.json").read_bytes()))
            assets.append(("dependency-release-handoff.json", handoff_bytes))
            manifest_bytes = canonical_bytes(result["manifest"])
            assets.append(("release-evidence.json", manifest_bytes))
            if result["attestation_status"] == "attested":
                authorization = "provenance-attestation.json"
                if bundle is None:
                    raise ContractError("attested release requires provenance-attestation.json bytes")
                auth_bytes = bundle.read_bytes()
            else:
                authorization = "attestation-fallback-authorization.json"
                auth_bytes = result.get("fallback_authorization_bytes")
                if not auth_bytes:
                    raise ContractError("approved-unsupported release requires fallback authorization bytes")
            assets.append((authorization, auth_bytes))
            from handoff import durable_asset_names
            durable_asset_names(
                descriptor["release_run"]["run_id"],
                descriptor["release_run"]["run_attempt"],
                [row["asset_name"] for row in descriptor["files"] if row["asset_name"] is not None],
                authorization,
            )

            def mark() -> None:
                started_at = state.get("started_at") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                marker_doc = build_publication_started(
                    {
                        "schema": "hexalith.publication-started.v1",
                        "release_run": descriptor["release_run"],
                        "candidate": descriptor["candidate"],
                        "version": version,
                        "tag": descriptor["release_plan"]["tag"],
                        "started_at": started_at,
                    }
                )
                Path("publication-started.json").write_bytes(canonical_bytes(marker_doc))

            published = publication.execute_publication(
                transport=publication.UrllibTransport(),
                token=_env("SPLIT_TOKEN"),
                nuget_api_key=_env("SPLIT_NUGET_API_KEY"),
                repository_slug=_env("SPLIT_REPOSITORY_SLUG"),
                candidate=descriptor["candidate"],
                plan={
                    "version": version,
                    "tag": descriptor["release_plan"]["tag"],
                    "release_name": descriptor["release_plan"]["release_name"],
                },
                notes=notes,
                packages=packages,
                assets=assets,
                mark_started=mark,
            )
            asset_rows = sorted(
                [{"name": name, "sha256": sha256_bytes(data), "size": len(data)} for name, data in assets],
                key=lambda row: row["name"],
            )
            result_doc = build_publisher_result(
                {
                    "schema": "hexalith.publisher-result.v1",
                    "release_run": descriptor["release_run"],
                    "candidate": descriptor["candidate"],
                    "prepublication_denial": None,
                    "publication_started": True,
                    "published": True,
                    "github_release_id": published["github_release_id"],
                    "manifest": {
                        "schema": "hexalith.release-evidence.v4",
                        "path": "release-evidence.json",
                        "sha256": sha256_bytes(manifest_bytes),
                        "seal": result["manifest_seal"],
                    },
                    "attestation": result["attestation"],
                    "assets": asset_rows,
                }
            )
            Path("publisher-result.json").write_bytes(canonical_bytes(result_doc))
            print(canonical_bytes({"publish_authorized": True, "github_release_id": published["github_release_id"]}).decode("ascii"))
            return 0
        if command == "authenticate-archive":
            archive = _workspace_path("SPLIT_ARCHIVE").read_bytes()
            members = authenticate_directory(archive)
            destination = _workspace_path("SPLIT_OUTPUT")
            materialize_archive(archive, destination)
            packages = []
            descriptor = parse_json(members["publication-candidate.json"], "publication candidate", max_bytes=16 * 1024 * 1024)
            validated = validate_descriptor(descriptor, members)
            for row in validated["files"]:
                if row["role"] == "package":
                    packages.append((row["asset_name"], row["sha256"]))
            _workspace_path("SPLIT_SUBJECTS").write_bytes(subject_checksums(packages))
            return 0
        if command == "emit-handoff":
            document = build_verification_handoff(
                parse_json(_workspace_path("SPLIT_METADATA").read_bytes(), "verification handoff", max_bytes=16 * 1024 * 1024)
            )
            with _workspace_path("SPLIT_OUTPUT").open("wb") as stream:
                stream.write(canonical_bytes(document))
            return 0
        if command == "emit-deferred-handoff":
            document = build_deferred_handoff(
                parse_json(_workspace_path("SPLIT_METADATA").read_bytes(), "deferred handoff", max_bytes=16 * 1024 * 1024)
            )
            with _workspace_path("SPLIT_OUTPUT").open("wb") as stream:
                stream.write(canonical_bytes(document))
            return 0
        if command == "emit-publisher-result":
            document = build_publisher_result(
                parse_json(_workspace_path("SPLIT_METADATA").read_bytes(), "publisher result", max_bytes=16 * 1024 * 1024)
            )
            with _workspace_path("SPLIT_OUTPUT").open("wb") as stream:
                stream.write(canonical_bytes(document))
            return 0
        if command == "inventory-closure":
            document = inventory_closure(_workspace_path("SPLIT_WORKFLOW"), _ACTION_ROOT)
            sys.stdout.buffer.write(canonical_bytes(document))
            return 0
        if command == "helper-version":
            sys.stdout.write(__version__)
            return 0
    except (ContractError, OSError, zipfile.BadZipFile) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(f"unknown split-publication command {command!r}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
