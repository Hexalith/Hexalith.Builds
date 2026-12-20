#!/usr/bin/env python3
"""Exact-source OCI container backfill for an existing immutable release; stdlib only.

Preserves the existing release tag, immutable GitHub Release, and NuGet packages.
Build runs without publication credentials; publish consumes only the authenticated
backfill artifact and pushes via pinned Skopeo with digest verification.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_config import ConfigError
from ci_pipeline import (PipelineError, contained_path, evaluated_properties,
                         initialize_submodules, prepare_config, publish_outputs, target_frameworks)
from oci_archive import OciError, inspect_archive, platform_identity
from oci_publish import HOST, Registry, publish as publish_oci
from release_build import (PROPERTIES, Project, audited_command, platform_for_rid,
                           publish_archives, publisher_created, release_flags, utc_second)
from release_draft import (CONTAINER_NAME, DIGEST, MAX_ARCHIVE, MAX_MANIFEST, DraftApi,
                           release_trailers, strict_json)
from release_publish import caller_workflow_path, positive, private_directory, version_tag
from release_state import ReleaseError, SHA, STABLE

SCHEMA = "hexalith.container-backfill.v1"
WORKFLOW_PATH = ".github/workflows/container-backfill.yml"
ARCHIVE_MEMBER = "containers/container-0.tar"
MANIFEST_MEMBER = "backfill-manifest.json"
RID_PATTERN = re.compile(r"[A-Za-z0-9_.-]+\Z")


# Trusted Builds data, never read from the checked-out module or dispatch inputs.
TENANTS = strict_json(Path(__file__).with_name("tenants-api-backfill.json").read_bytes())


def parse_runtimes(value: str) -> tuple[tuple[str, ...], list[str]]:
    if not isinstance(value, str) or not value.strip():
        raise ReleaseError("runtimes must list at least one RID")
    rids = tuple(part.strip() for part in value.split(";") if part.strip())
    if not rids or any(RID_PATTERN.fullmatch(rid) is None for rid in rids):
        raise ReleaseError("runtimes contains an invalid RID")
    platforms = [platform_identity(platform_for_rid(rid)) for rid in rids]
    if len(set(platforms)) != len(platforms):
        raise ReleaseError("runtimes contains duplicate container platforms")
    return rids, sorted(platforms)


def validate_inputs(*, version: str, sha: str, container_repository: str, runtimes: str,
                    project: str | None = None) -> tuple[tuple[str, ...], list[str]]:
    if not isinstance(version, str) or not STABLE.fullmatch("v" + version):
        raise ReleaseError("version must be stable major.minor.patch")
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        raise ReleaseError("sha must be a full lowercase 40-hex commit SHA")
    if not isinstance(container_repository, str) or not CONTAINER_NAME.fullmatch(container_repository):
        raise ReleaseError("container-repository must be a valid OCI repository name")
    if project is not None:
        if (not isinstance(project, str) or not project.endswith(".csproj")
                or project.startswith(("/", "references/", ".github/", ".git/"))
                or "\\" in project or any(part in ("", ".", "..") for part in project.split("/"))):
            raise ReleaseError("project must be a safe repository-relative .csproj path")
    return parse_runtimes(runtimes)


def check_reader_target(repository, version, sha, container, runtimes, project):
    if repository != TENANTS["repository"]:
        return
    if (version, sha, container, runtimes, project) != (
            TENANTS["version"], TENANTS["sha"], TENANTS["container"],
            TENANTS["runtimes"], TENANTS["project"]):
        raise ReleaseError("backfill differs from the reviewed Tenants API target")


def reader_dependencies(root: Path, project: str) -> dict:
    """Check the API restore graph, including private build-time dependencies."""
    assets = contained_path(root, str(Path(project).parent / "obj/project.assets.json"), kind="assets")
    document = strict_json(assets.read_bytes())
    try:
        project_path = document["project"]["restore"]["projectPath"]
        targets = document["targets"]
    except (KeyError, TypeError) as error:
        raise ReleaseError("missing Tenants API restore evidence") from error
    if project_path != str(root / project) or not isinstance(targets, dict) or not targets:
        raise ReleaseError("unexpected Tenants API restore project or targets")
    pins = TENANTS["dependencies"]
    for target in targets.values():
        if not isinstance(target, dict):
            raise ReleaseError("invalid Tenants API restore target")
        resolved = {}
        for key, package in target.items():
            name, _, version = key.partition("/")
            if name in pins:
                if name in resolved or not isinstance(package, dict) or package.get("type") != "package":
                    raise ReleaseError(f"expected exactly one package for {name}")
                resolved[name] = version
        if resolved != pins:
            raise ReleaseError("Tenants API restore differs from the reviewed package pins")
    return resolved


def verified_release_trailers(release, version, sha):
    """Authenticate the immutable bot release before evaluating its inventory."""
    if (not isinstance(release, dict)
            or type(release.get("id")) is not int or release["id"] < 1
            or release.get("draft") is not False or release.get("prerelease") is not False
            or release.get("immutable") is not True
            or not isinstance(release.get("author"), dict)
            or release["author"].get("login") != "github-actions[bot]"
            or release.get("tag_name") != "v" + version
            or release.get("target_commitish") != sha
            or not isinstance(release.get("body"), str)):
        raise ReleaseError("existing release v" + version + " is not an immutable bot release for " + sha)
    trailers = release_trailers(release["body"])
    if trailers["sha"] != sha:
        raise ReleaseError("existing release trailer SHA differs from requested source")
    return trailers


def verify_existing_release(api: DraftApi, *, version: str, sha: str, container_repository="",
                            runtimes="", project="") -> dict:
    """Require a package-only release except for the exact reviewed API addition."""
    check_reader_target(api.repository, version, sha, container_repository, runtimes, project)
    release = api.get(f"/repos/{api.repository}/releases/tags/v{version}", deadline=api.clock() + 120)
    trailers = verified_release_trailers(release, version, sha)
    if api.repository == TENANTS["repository"]:
        original = {"release": release["id"], "run": trailers["artifact-run"],
                    "artifact": trailers["artifact-id"], "digest": trailers["artifact-digest"],
                    "inventory": trailers["inventory"]}
        if (original != TENANTS["original"] or "companion-id" in trailers
                or container_repository in trailers["inventory"]["containers"]):
            raise ReleaseError("Tenants release inventory or original artifact changed")
    elif trailers["inventory"]["containers"]:
        raise ReleaseError("existing release already declares container images; backfill refused")
    version_tag(api, {"version": version, "sha": sha}, required=True)
    comparison = api.get(f"/repos/{api.repository}/compare/{sha}...main", deadline=api.clock() + 120)
    if not isinstance(comparison, dict) or comparison.get("status") not in ("ahead", "identical"):
        raise ReleaseError("release source commit is not an ancestor of main")
    return {
        "release_id": release["id"],
        "tag": "v" + version,
        "sha": sha,
        "original_run": trailers["artifact-run"],
        "original_artifact_id": trailers["artifact-id"],
        "original_artifact_digest": trailers["artifact-digest"],
    }


def evaluate_target_project(root: Path, project_path: str, *, container_repository: str,
                            rids: tuple[str, ...], flags: list[str]) -> Project:
    contained_path(root, project_path, kind="project")
    properties = (*PROPERTIES, "EnableContainer")
    outer = evaluated_properties(root, project_path, properties=properties, flags=flags)
    frameworks = target_frameworks(outer)
    if outer["IsCrossTargetingBuild"].lower() == "true" and not frameworks:
        raise PipelineError(f"{project_path}: missing inner target frameworks")
    values = [evaluated_properties(root, project_path, framework=framework,
              properties=properties, flags=flags) for framework in frameworks] or [outer]
    if len(values) != 1:
        raise PipelineError(f"{project_path}: container backfill requires one evaluated target framework")
    row = values[0]
    if row["IsTestProject"].lower() == "true":
        raise PipelineError(f"{project_path}: test projects cannot be backfilled as containers")
    if row["HexalithPublishContainer"].lower() != "true" and row["EnableContainer"].lower() != "true":
        raise PipelineError(f"{project_path}: project does not enable container publishing")
    framework = row["TargetFramework"]
    effective = evaluated_properties(root, project_path, framework=framework,
                                     properties=properties, flags=flags,
                                     targets=("ComputeContainerConfig",))
    actual_repo = effective["ContainerRepository"]
    if actual_repo != container_repository:
        raise PipelineError(
            f"{project_path}: ContainerRepository {actual_repo!r} differs from requested {container_repository!r}")
    restore_rids = tuple(dict.fromkeys([*rids, *(rid.strip()
        for prop in ("RuntimeIdentifier", "RuntimeIdentifiers")
        for rid in row[prop].split(";") if rid.strip())]))
    return Project(project_path, "", actual_repo, framework, rids, restore_rids, False)


def build_backfill(workspace: Path, output: Path, *, repository: str, version: str, sha: str,
                   project_path: str, container_repository: str, runtimes: str,
                   clock=utc_second) -> dict:
    rids, expected_platforms = validate_inputs(
        version=version, sha=sha, container_repository=container_repository,
        runtimes=runtimes, project=project_path)
    check_reader_target(repository, version, sha, container_repository, runtimes, project_path)
    prepared = prepare_config(workspace, repository=repository)
    if prepared.solution == "none":
        raise PipelineError("container backfill requires a configured solution")
    output = output.resolve()
    if output.exists():
        raise PipelineError("container backfill output directory already exists")
    output.mkdir(parents=True)
    initialize_submodules(prepared)
    created = publisher_created(clock)
    flags = [
        *release_flags(version, sha, repository),
        f"-p:ContainerProvenanceCreated={created}",
        f"-p:ContainerProvenanceSourceSha={sha}",
        f"-p:ContainerProvenanceReleaseVersion={version}",
        "-p:ContainerGenerateLabelsImageCreated=false",
        "-p:ContainerRegistry=",
    ]
    target = evaluate_target_project(
        prepared.root, project_path, container_repository=container_repository,
        rids=rids, flags=flags)
    resolved_project = str(contained_path(prepared.root, target.path, kind="project"))
    restore_flags = ['-p:RuntimeIdentifiers="' + ";".join(target.restore_runtimes) + '"'] if target.restore_runtimes else []
    audited_command(["dotnet", "restore", resolved_project, *flags, *restore_flags], prepared.root, version)
    evidence = {}
    if repository == TENANTS["repository"]:
        evidence = {"resolvedDependencies": reader_dependencies(prepared.root, target.path)}
    audited_command(["dotnet", "build", resolved_project, "--no-restore", *flags], prepared.root, version)
    destination = output / ARCHIVE_MEMBER
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hexalith-container-backfill-") as temporary:
        graph = publish_archives(
            prepared.root, target, Path(temporary), destination,
            flags=flags, revision=sha, version=version, repository=repository,
            created=created, scratch_prefix="container-0-",
            execute=lambda arguments, root: audited_command(arguments, root, version))
    if sorted(graph["platforms"]) != expected_platforms:
        raise OciError("assembled OCI platforms differ from requested runtimes")
    manifest = {
        **evidence,
        "schema": SCHEMA,
        "repository": repository,
        "sha": sha,
        "version": version,
        "project": target.path,
        "created": created,
        "container": {
            "name": target.container,
            "path": ARCHIVE_MEMBER,
            "platforms": graph["platforms"],
            "root": graph["root"],
            "children": graph["children"],
        },
    }
    (output / MANIFEST_MEMBER).write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def extract_backfill_artifact(payload: bytes, *, digest: str, repository: str, version: str,
                              sha: str, container_repository: str, expected_platforms: list[str]) -> tuple[dict, bytes, dict]:
    if not DIGEST.fullmatch(digest):
        raise ReleaseError("invalid backfill artifact digest")
    if "sha256:" + hashlib.sha256(payload).hexdigest() != digest:
        raise ReleaseError("backfill artifact SHA-256 mismatch")
    files = {}
    total = 0
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            for info in archive.infolist():
                name = info.filename
                if name.endswith("/"):
                    continue
                if name not in (MANIFEST_MEMBER, ARCHIVE_MEMBER) or name in files:
                    raise ReleaseError("unexpected or duplicate backfill artifact member")
                if info.external_attr >> 16 & 0o170000 == 0o120000:
                    raise ReleaseError("symlink in backfill artifact")
                total += info.file_size
                if info.file_size > MAX_ARCHIVE or total > MAX_ARCHIVE:
                    raise ReleaseError("oversized backfill artifact")
                limit = MAX_MANIFEST if name == MANIFEST_MEMBER else MAX_ARCHIVE
                with archive.open(info) as stream:
                    data = stream.read(limit + 1)
                if len(data) > limit or len(data) != info.file_size:
                    raise ReleaseError("backfill artifact member size mismatch")
                files[name] = data
    except (zipfile.BadZipFile, OSError, ValueError) as error:
        raise ReleaseError("invalid backfill artifact archive") from error
    if set(files) != {MANIFEST_MEMBER, ARCHIVE_MEMBER}:
        raise ReleaseError("backfill artifact must contain manifest and container archive")
    manifest = strict_json(files[MANIFEST_MEMBER])
    if (not isinstance(manifest, dict)
            or manifest.get("schema") != SCHEMA
            or manifest.get("repository") != repository
            or manifest.get("sha") != sha
            or manifest.get("version") != version
            or not isinstance(manifest.get("created"), str)
            or not isinstance(manifest.get("container"), dict)):
        raise ReleaseError("backfill manifest identity mismatch")
    container = manifest["container"]
    if (container.get("name") != container_repository
            or container.get("path") != ARCHIVE_MEMBER
            or sorted(container.get("platforms") or []) != expected_platforms):
        raise ReleaseError("backfill manifest container metadata mismatch")
    graph = inspect_archive(
        io.BytesIO(files[ARCHIVE_MEMBER]),
        revision=sha, version=version, repository=repository,
        name=container_repository, platforms=expected_platforms,
        created=manifest["created"])
    if graph["root"] != container.get("root") or graph["children"] != container.get("children"):
        raise ReleaseError("backfill OCI archive digests differ from manifest")
    return manifest, files[ARCHIVE_MEMBER], graph


def authenticate_backfill_run(api: DraftApi, *, artifact_run: int, artifact_id: int,
                              artifact_digest: str, workflow_ref: str, head_sha: str) -> None:
    path = caller_workflow_path(api.repository, workflow_ref)
    if path != WORKFLOW_PATH:
        raise ReleaseError("container backfill must run from " + WORKFLOW_PATH + " on main")
    run = api.get(f"/repos/{api.repository}/actions/runs/{artifact_run}", deadline=api.clock() + 120)
    if (not isinstance(run, dict) or run.get("id") != artifact_run
            or run.get("path") != WORKFLOW_PATH
            or run.get("event") != "workflow_dispatch"
            or run.get("head_branch") != "main"
            or run.get("head_sha") != head_sha):
        raise ReleaseError("backfill producing run identity mismatch")
    if api.repository == TENANTS["repository"] and (
            run.get("conclusion") != "success" or run.get("status") != "completed"):
        raise ReleaseError("Tenants requires a separate successful backfill build run")
    metadata = api.get(f"/repos/{api.repository}/actions/artifacts/{artifact_id}", deadline=api.clock() + 120)
    workflow_run = metadata.get("workflow_run") if isinstance(metadata, dict) else None
    if (not isinstance(metadata, dict)
            or metadata.get("id") != artifact_id
            or (api.repository == TENANTS["repository"] and metadata.get("name") != "hexalith-container-backfill")
            or metadata.get("expired") is not False
            or metadata.get("digest") != artifact_digest
            or not isinstance(workflow_run, dict)
            or workflow_run.get("id") != artifact_run):
        raise ReleaseError("backfill artifact metadata mismatch")


def publish_backfill(api: DraftApi, *, version: str, sha: str, container_repository: str,
                     runtimes: str, artifact_id: str, artifact_digest: str, artifact_run: str,
                     workflow_ref: str, head_sha: str, username: str, password: str,
                     publisher=publish_oci) -> dict:
    _, expected_platforms = validate_inputs(
        version=version, sha=sha, container_repository=container_repository, runtimes=runtimes)
    art_id = positive(artifact_id)
    art_run = positive(artifact_run)
    if not SHA.fullmatch(head_sha):
        raise ReleaseError("invalid workflow head SHA")
    if not username or not password:
        raise ReleaseError("registry push credentials are required for container backfill")
    authenticate_backfill_run(
        api, artifact_run=art_run, artifact_id=art_id, artifact_digest=artifact_digest,
        workflow_ref=workflow_ref, head_sha=head_sha)
    reader = api.repository == TENANTS["repository"]
    release_info = verify_existing_release(
        api, version=version, sha=sha, container_repository=container_repository, runtimes=runtimes,
        project=TENANTS["project"] if reader else "")
    payload = api.artifact_bytes(art_id)
    manifest, tar_bytes, graph = extract_backfill_artifact(
        payload, digest=artifact_digest, repository=api.repository, version=version,
        sha=sha, container_repository=container_repository, expected_platforms=expected_platforms)
    evidence = {}
    if reader:
        if (manifest.get("project") != TENANTS["project"]
                or manifest.get("resolvedDependencies") != TENANTS["dependencies"]):
            raise ReleaseError("Tenants API project or restore evidence mismatch")
        evidence = {"resolvedDependencies": manifest["resolvedDependencies"], "original": TENANTS["original"]}
    directory = private_directory()
    try:
        archive_path = directory / "container.tar"
        archive_path.write_bytes(tar_bytes)
        options = {}
        if reader:
            options["registry"] = Registry(container_repository, username, password, require_absent=True)
        publisher(archive_path, container_repository, version, graph, username, password, **options)
    finally:
        if directory.exists():
            shutil.rmtree(directory)
    return {
        **evidence,
        "schema": "hexalith.container-backfill-outcome.v1",
        "repository": api.repository,
        "version": version,
        "tag": release_info["tag"],
        "releaseId": release_info["release_id"],
        "sourceRevision": sha,
        "project": manifest["project"],
        "created": manifest["created"],
        "containerRepository": container_repository,
        "platforms": graph["platforms"],
        "taggedReference": f"{HOST}/{container_repository}:{version}",
        "immutableReference": f"{HOST}/{container_repository}@{graph['root']}",
        "rootDigest": graph["root"],
        "childManifestDigests": graph["children"],
        "backfillRunId": art_run,
        "backfillArtifactId": art_id,
        "backfillArtifactDigest": artifact_digest,
    }


def write_summary(outcome: dict, summary_path: str) -> None:
    if not summary_path:
        return
    lines = [
        f"## Container Backfill Published (`{outcome['tag']}`)",
        "",
        f"- **Tagged image:** `{outcome['taggedReference']}`",
        f"- **Immutable reference:** `{outcome['immutableReference']}`",
        f"- **Root index digest:** `{outcome['rootDigest']}`",
        f"- **Child manifest digest(s):** {', '.join(f'`{d}`' for d in outcome['childManifestDigests'])}",
        f"- **Platforms:** {', '.join(f'`{p}`' for p in outcome['platforms'])}",
        f"- **Source revision:** `{outcome['sourceRevision']}`",
        f"- **Preserved release:** `{outcome['tag']}` (ID `{outcome['releaseId']}`, unchanged; NuGet packages untouched)",
        "",
    ]
    with open(summary_path, "a", encoding="utf-8") as stream:
        stream.write("\n".join(lines))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", choices=("prepare", "build", "publish"), required=True)
    args = parser.parse_args()
    try:
        if sys.version_info < (3, 12):
            raise ReleaseError("Python 3.12 or later is required")
        repository = os.environ["GITHUB_REPOSITORY"]
        version = os.environ.get("BACKFILL_VERSION", "")
        sha = os.environ.get("BACKFILL_SHA", "")
        container_repository = os.environ.get("BACKFILL_CONTAINER_REPOSITORY", "")
        runtimes = os.environ.get("BACKFILL_RUNTIMES", "linux-x64")
        if args.phase in ("prepare", "build"):
            project = os.environ.get("BACKFILL_PROJECT", "")
            validate_inputs(
                version=version, sha=sha, container_repository=container_repository,
                runtimes=runtimes, project=project)
            workspace = Path(os.environ["GITHUB_WORKSPACE"])
            actual = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=workspace, text=True).strip()
            if actual != sha:
                raise ReleaseError("checkout HEAD does not match requested backfill source SHA")
            if args.phase == "prepare":
                api = DraftApi(repository, os.environ.get("GITHUB_TOKEN", ""),
                               os.environ.get("GITHUB_API_URL", "https://api.github.com"))
                verify_existing_release(api, version=version, sha=sha, container_repository=container_repository,
                                        runtimes=runtimes, project=project)
                prepared = prepare_config(workspace, repository=repository)
                if prepared.solution == "none":
                    raise ReleaseError("container backfill requires a configured solution")
                publish_outputs({"global-json": prepared.global_json})
            else:
                manifest = build_backfill(
                    workspace, Path(os.environ["BACKFILL_OUTPUT"]),
                    repository=repository, version=version, sha=sha,
                    project_path=project, container_repository=container_repository,
                    runtimes=runtimes)
                publish_outputs({
                    "root-digest": manifest["container"]["root"],
                    "child-digests": ",".join(manifest["container"]["children"]),
                    "platforms": ",".join(manifest["container"]["platforms"]),
                    "created": manifest["created"],
                })
        else:
            api = DraftApi(repository, os.environ.get("GITHUB_TOKEN", ""),
                           os.environ.get("GITHUB_API_URL", "https://api.github.com"))
            outcome = publish_backfill(
                api,
                version=version, sha=sha,
                container_repository=container_repository, runtimes=runtimes,
                artifact_id=os.environ.get("BACKFILL_ARTIFACT_ID", ""),
                artifact_digest=os.environ.get("BACKFILL_ARTIFACT_DIGEST", ""),
                artifact_run=os.environ.get("BACKFILL_ARTIFACT_RUN", ""),
                workflow_ref=os.environ.get("GITHUB_WORKFLOW_REF", ""),
                head_sha=os.environ.get("GITHUB_SHA", ""),
                username=os.environ.get("REGISTRY_USERNAME", ""),
                password=os.environ.get("REGISTRY_PASSWORD", ""),
            )
            outcome_dir = private_directory()
            outcome_path = outcome_dir / "outcome.json"
            outcome_path.write_text(json.dumps(outcome, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            write_summary(outcome, os.environ.get("GITHUB_STEP_SUMMARY", ""))
            publish_outputs({
                "outcome-path": str(outcome_path),
                "immutable-reference": outcome["immutableReference"],
                "root-digest": outcome["rootDigest"],
                "child-digests": ",".join(outcome["childManifestDigests"]),
            })
        return 0
    except (ConfigError, OciError, PipelineError, ReleaseError, OSError, KeyError, ValueError, subprocess.CalledProcessError) as error:
        print("container backfill failed: " + json.dumps(str(error), ensure_ascii=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
