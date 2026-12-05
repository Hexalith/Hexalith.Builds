"""Nonpublishing, private OCI inputs for hosted product assertions."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import re
import tempfile

from ci_debug_source import direct_gitlink, git_clone, isolated_msbuild, owned_project
from ci_pipeline import PipelineError, evaluated_properties, run_command, solution_projects
from ci_rollout import file_digest
from oci_archive import docker_amd64_view, dual_linux_platforms
from release_build import (CONTAINER_NAME, PROPERTIES, Project, publish_archives,
                           platform_for_rid, publisher_created, release_flags)

# A private, stable, nonpublished tag consumed by the product job.
VERSION = "0.0.0"
PREPARED_PROPERTIES = (*PROPERTIES, "IsPublishable", "EnableContainer", "ContainerRegistry", "ContainerBaseImage")


def prepared_runtimes(declared: dict, base_image: str) -> tuple[str, str]:
    """Keep the project's Linux ABI when preparing both target architectures."""
    for key in ("ContainerRuntimeIdentifiers", "ContainerRuntimeIdentifier", "RuntimeIdentifiers", "RuntimeIdentifier"):
        if declared[key]:
            selections = [rid.strip() for rid in declared[key].split(";")]
            break
    else:
        # The SDK normally defaults to the host's Linux RID even when a
        # project explicitly selects an Alpine container base.
        tag = base_image.partition("@")[0].rsplit("/", 1)[-1].partition(":")[2]
        selections = ["linux-musl-x64" if re.search(r"(?:^|[-.])alpine(?:[0-9.-]|$)", tag) else "linux-x64"]
    prefixes = {rid.rsplit("-", 1)[0] for rid in selections}
    if (len(prefixes) != 1 or not prefixes <= {"linux", "linux-musl"}
            or len(selections) != len(set(selections))
            or any(platform_for_rid(rid)["architecture"] not in ("amd64", "arm64") for rid in selections)):
        raise PipelineError("prepared OCI requires a consistent Linux amd64/arm64 runtime ABI")
    prefix, = prefixes
    return prefix + "-x64", prefix + "-arm64"


def archive_entry(path: Path, base: Path) -> dict:
    path.chmod(0o400)
    return {"path": path.relative_to(base).as_posix(), "sha256": file_digest(path)}


def build_archives(prepared, declarations: list, identity: dict, directory: Path) -> dict:
    """Use only the committed source and exact existing direct dependencies."""
    with (tempfile.TemporaryDirectory(prefix="checkout-", dir=directory) as work, isolated_msbuild()):
        source = Path(work) / "source"
        git_clone(prepared.workspace, source, identity["source"])
        for path in prepared.submodules:
            commit = direct_gitlink(prepared.workspace, path)
            (source / path).parent.mkdir(parents=True, exist_ok=True)
            git_clone(prepared.workspace / path, source / path, commit)
        checkout = replace(prepared, workspace=source,
                           root=source / prepared.root.relative_to(prepared.workspace))
        return build_source_archives(checkout, declarations, identity, directory)


def build_source_archives(prepared, declarations: list, identity: dict, directory: Path) -> dict:
    source, repository = identity["source"], identity["repository"]
    root = prepared.root
    solution = set(solution_projects(root, prepared.document["solution"]))
    created = publisher_created()
    flags = [*release_flags(VERSION, source, repository),
             f"-p:ContainerProvenanceCreated={created}", "-p:ContainerGenerateLabelsImageCreated=false"]
    result, names = {}, set()
    for entry in declarations:
        project = root / entry["project"]
        owned_project(project, root, {})
        if entry["project"] not in solution:
            raise PipelineError(f"{entry['project']}: prepared OCI project is not in the solution")
        with tempfile.TemporaryDirectory(prefix="publish-", dir=directory) as work:
            scratch = Path(work)
            local_flags = [*flags, "-p:UseArtifactsOutput=true", f"-p:ArtifactsPath={scratch / 'sdk'}"]
            evaluated = evaluated_properties(root, entry["project"], properties=PREPARED_PROPERTIES, flags=local_flags)
            framework = evaluated["TargetFramework"]
            if (not framework or evaluated["TargetFrameworks"] or evaluated["IsTestProject"].lower() == "true"
                    or evaluated["IsPublishable"].lower() == "false"
                    or not any(evaluated[key].lower() == "true" for key in ("EnableContainer", "HexalithPublishContainer"))):
                raise PipelineError(f"{entry['project']}: an enabled, publishable single-framework container project is required")
            effective = evaluated_properties(root, entry["project"], framework=framework, properties=PREPARED_PROPERTIES,
                                             flags=local_flags, targets=("ComputeContainerConfig",))
            name, registry = effective["ContainerRepository"], effective["ContainerRegistry"]
            if not CONTAINER_NAME.fullmatch(name) or name in names:
                raise PipelineError(f"{entry['project']}: invalid or duplicate prepared OCI repository")
            names.add(name)
            image = f"{registry}/{name}:{VERSION}" if registry else f"{name}:{VERSION}"
            runtimes = prepared_runtimes(evaluated, effective["ContainerBaseImage"])
            selected = Project(entry["project"], "", name, framework, runtimes)
            run_command(["dotnet", "restore", str(project), *local_flags,
                         '-p:RuntimeIdentifiers="' + ";".join(runtimes) + '"'], root)
            archive = directory / (entry["id"] + ".oci.tar")
            graph = publish_archives(root, selected, scratch, archive, flags=local_flags,
                                     revision=source, version=VERSION, repository=repository,
                                     created=created, execute=run_command)
            if not dual_linux_platforms(graph["platforms"]):
                raise PipelineError(f"{entry['project']}: prepared OCI platform mismatch")
            files = {"oci": archive_entry(archive, directory)}
            record = {"image": image, "platforms": graph["platforms"], "index": graph["root"], "files": files}
            if entry["dockerAmd64"]:
                compat = directory / (entry["id"] + ".docker-amd64.tar")
                record["amd64Manifest"] = docker_amd64_view(archive, compat, revision=source, version=VERSION,
                                                           repository=repository, name=name, tag=image)
                files["dockerAmd64"] = archive_entry(compat, directory)
            result[entry["id"]] = record
    return result
