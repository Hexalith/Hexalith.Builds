#!/usr/bin/env python3
"""Produce a frozen, versioned, audited release payload without publishing it."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_pipeline import (NUGET_CONFIG, PipelineError, PreparedConfig, contained_path,
                         evaluated_properties, initialize_submodules, prepare_config,
                         publish_outputs, solution_projects, target_frameworks)
from ci_config import ConfigError, _read_json
from oci_archive import OciError, combine_archives, inspect_archive
from release_state import MCPCLI_PACKAGES, MCPCLI_REPOSITORY, SHA, STABLE

TARGETS = Path(__file__).resolve().parents[1] / "release-build/release.targets"
PROPERTIES = ("TargetFramework", "TargetFrameworks", "IsCrossTargetingBuild", "IsTestProject",
              "IsPackable", "PackageId", "HexalithVerifyPublishedPackage", "HexalithPublishContainer", "ContainerRepository",
              "AssemblyName", "RuntimeIdentifier", "RuntimeIdentifiers", "ContainerRuntimeIdentifier",
              "ContainerRuntimeIdentifiers", "NETCoreSdkPortableRuntimeIdentifier")
AUDIT = re.compile(r"\b(?:warning|error)\s+(NU190[0345])\s*:", re.IGNORECASE)
PACKAGE_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\Z")
CONTAINER_NAME = re.compile(r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*\Z")
# The legacy publisher's ContainerProvenanceCreated rule: an exact UTC RFC 3339
# second (no fraction or offset) that strptime accepts as a real UTC date and time.
CREATED = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z")
CREATED_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


@dataclass(frozen=True)
class Project:
    path: str
    package: str
    container: str
    framework: str
    runtimes: tuple[str, ...]
    restore_runtimes: tuple[str, ...] = ()
    verify_published: bool = False


def release_flags(version: str, sha: str, repository: str) -> list[str]:
    """Global audit/version settings cannot be demoted by imported product props."""
    if not STABLE.fullmatch("v" + version) or not SHA.fullmatch(sha):
        raise PipelineError("release requires a stable version and full commit SHA")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise PipelineError("invalid release repository")
    return ["-noAutoResponse", "-p:Configuration=Release", "-p:UseHexalithProjectReferences=false",
            "-p:ShouldUnsetParentConfigurationAndPlatform=false",
            "-warnaserror:NU1900;NU1903;NU1904;NU1905", "-p:NuGetAudit=true", "-p:NuGetAuditMode=all",
            "-p:NuGetAuditLevel=low", f"-p:RestoreConfigFile={NUGET_CONFIG.resolve()}",
            "-p:EnableNETAnalyzers=true", "-p:RunAnalyzers=true", "-p:RunAnalyzersDuringBuild=true",
            f"-p:Version={version}", f"-p:PackageVersion={version}", f"-p:RepositoryCommit={sha}",
            f"-p:SourceRevisionId={sha}", f"-p:RepositoryUrl=https://github.com/{repository}",
            "-p:RepositoryType=git", "-p:PublishRepositoryUrl=true", "-p:ContinuousIntegrationBuild=true",
            "-p:GeneratePackageOnBuild=false", "-p:IncludeSymbols=false", "-p:IncludeSource=false",
            f"-p:CustomAfterMicrosoftCommonTargets={TARGETS}",
            f"-p:CustomAfterMicrosoftCommonCrossTargetingTargets={TARGETS}",
            f"-p:ContainerImageTag={version}", "-p:ContainerImageTags=", "-p:AutoGenerateImageTag=false",
            "-p:EnableSdkContainerSupport=true", "-p:ContainerImageFormat=OCI",
            "-p:ContainerGenerateLabelsImageSource=false", "-p:ContainerGenerateLabelsImageRevision=false",
            "-p:ContainerGenerateLabelsImageVersion=false"]


def utc_second() -> str:
    """The publisher clock: the current UTC instant truncated to one second."""
    return datetime.now(timezone.utc).strftime(CREATED_FORMAT)


def publisher_created(clock=utc_second) -> str:
    """Read the publisher clock once and accept only an exact real UTC RFC 3339 second."""
    created = clock()
    if not isinstance(created, str) or not CREATED.fullmatch(created):
        raise PipelineError("release created instant must be an exact UTC RFC 3339 second")
    try:
        datetime.strptime(created, CREATED_FORMAT)
    except ValueError as error:
        raise PipelineError("release created instant must be a real UTC date and time") from error
    return created


def audited_command(arguments: list[str], root: Path, version: str) -> None:
    """Retain the product exit status and diagnose only actual SDK audit failures."""
    environment = os.environ.copy()
    environment.update(DOTNET_CLI_UI_LANGUAGE="en-US", DOTNET_NOLOGO="1")
    try:
        with subprocess.Popen(arguments, cwd=root, env=environment, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
            blocked = False
            for line in process.stdout:
                print(line, end="", flush=True)
                blocked = blocked or bool(AUDIT.search(line))
            code = process.wait()
    except OSError as error:
        raise PipelineError(f"cannot execute {arguments[0]}: {error}") from error
    if code:
        if blocked:
            print(f"v{version} blocked by a vulnerable package", file=sys.stderr, flush=True)
        raise PipelineError(f"release {arguments[1]} failed ({code})", code)


def platform_for_rid(rid: str) -> dict[str, str]:
    match = re.fullmatch(r"(linux(?:-musl)?|win|osx)-(x64|arm64|arm|x86)", rid)
    if not match:
        raise PipelineError(f"unsupported container runtime metadata: {rid!r}")
    system = {"linux": "linux", "linux-musl": "linux", "win": "windows", "osx": "darwin"}[match[1]]
    architecture = {"x64": "amd64", "arm64": "arm64", "arm": "arm", "x86": "386"}[match[2]]
    return {"os": system, "architecture": architecture, **({"variant": "v7"} if match[2] == "arm" else {})}


def runtime_ids(values: dict[str, str]) -> tuple[str, ...]:
    # ComputeContainerConfig has applied SDK defaults. Its explicit singular
    # ContainerRuntimeIdentifier (including one inherited from RuntimeIdentifier)
    # selects a single image even when plural properties are also populated.
    text = (values["ContainerRuntimeIdentifier"] or values["RuntimeIdentifier"]
            or values["ContainerRuntimeIdentifiers"] or values["RuntimeIdentifiers"])
    if not text:
        host = values["NETCoreSdkPortableRuntimeIdentifier"].split("-")
        if len(host) < 2:
            raise PipelineError("SDK container runtime metadata missing")
        text = "linux-" + host[-1]
    rids = tuple(part.strip() for part in text.split(";") if part.strip())
    platforms = [platform_for_rid(rid) for rid in rids]
    if not rids or len({json.dumps(platform, sort_keys=True) for platform in platforms}) != len(rids):
        raise PipelineError("duplicate or missing container platform metadata")
    return rids


def discover_projects(prepared: PreparedConfig, flags: list[str], *, memories=False) -> tuple[Project, ...]:
    """Evaluate imports and each inner TFM; reject ambiguous publish identities."""
    result, packages, containers = [], set(), set()
    container_property = "EnableContainer" if memories else "HexalithPublishContainer"
    properties = (*PROPERTIES, "EnableContainer") if memories else PROPERTIES
    compatibility = {case["project"] for case in prepared.document.get("buildProjects", [])}
    paths = [path for path in solution_projects(prepared.root, prepared.document["solution"])
             if path not in compatibility]

    def evaluate_one(path: str) -> Project:
        outer = evaluated_properties(prepared.root, path, properties=properties, flags=flags)
        frameworks = target_frameworks(outer)
        if outer["IsCrossTargetingBuild"].lower() == "true" and not frameworks:
            raise PipelineError(f"{path}: missing inner target frameworks")
        values = [evaluated_properties(prepared.root, path, framework=framework,
                  properties=properties, flags=flags) for framework in frameworks] or [outer]
        for value in [outer, *values]:
            for name in ("IsPackable", "IsTestProject", container_property, "IsCrossTargetingBuild", "HexalithVerifyPublishedPackage"):
                if value[name].lower() not in ("", "true", "false"):
                    raise PipelineError(f"{path}: invalid {name}")
        identities = [(value["IsPackable"].lower() == "true", value["PackageId"],
                       value["IsTestProject"].lower() == "true", value[container_property].lower() == "true",
                       value["ContainerRepository"] or value["AssemblyName"]) for value in values]
        if len(set(identities)) != 1:
            raise PipelineError(f"{path}: release identities differ across target frameworks")
        policies = {value["HexalithVerifyPublishedPackage"].lower() == "true" for value in [outer, *values]}
        if len(policies) != 1:
            raise PipelineError(f"{path}: published package verification differs across target frameworks")
        verify_published = policies.pop()
        packable, package, test, container, _ = identities[0]
        if verify_published and (not packable or test):
            raise PipelineError(f"{path}: published package verification requires a real packable non-test project")
        package = package if packable else ""
        enabled_container = container and not test
        name = ""
        if package and not PACKAGE_ID.fullmatch(package):
            raise PipelineError(f"{path}: invalid or duplicate package identity")
        if enabled_container and len(values) != 1:
            raise PipelineError(f"{path}: container requires one evaluated target framework")
        if enabled_container:
            # Repository normalization and runtime defaults belong to the SDK,
            # including its lower-case AssemblyName fallback and RID precedence.
            effective = evaluated_properties(prepared.root, path, framework=values[0]["TargetFramework"],
                properties=properties, flags=flags, targets=("ComputeContainerConfig",))
            name = effective["ContainerRepository"]
            if not CONTAINER_NAME.fullmatch(name):
                raise PipelineError(f"{path}: invalid or duplicate container identity")
            rids = ("linux-x64", "linux-arm64") if memories else runtime_ids(effective)
        else:
            rids = ()
        restore_rids = tuple(dict.fromkeys([*rids, *(rid.strip() for value in values
            for property_name in ("RuntimeIdentifier", "RuntimeIdentifiers")
            for rid in value[property_name].split(";") if rid.strip())]))
        if any(not re.fullmatch(r"[A-Za-z0-9_.-]+", rid) for rid in restore_rids):
            raise PipelineError(f"{path}: invalid restore runtime metadata")
        return Project(path, package, name, values[0]["TargetFramework"] if name else "", rids, restore_rids, verify_published)

    if len(paths) > 1:
        workers = max(1, min(len(paths), os.cpu_count() or 4, 16))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(evaluate_one, path) for path in paths]
            evaluated = [future.result() for future in futures]
    else:
        evaluated = [evaluate_one(path) for path in paths]

    for project in evaluated:
        if project.package:
            folded = project.package.casefold()
            if folded in packages:
                raise PipelineError(f"{project.path}: invalid or duplicate package identity")
            packages.add(folded)
        if project.container:
            if project.container in containers:
                raise PipelineError(f"{project.path}: invalid or duplicate container identity")
            containers.add(project.container)
        result.append(project)
    return tuple(result)


def require_mcpcli_packages(root: Path, projects: tuple[Project, ...]) -> None:
    """Require the approved pair from the same evaluated projects that will be packed."""
    if any(project.container for project in projects):
        raise PipelineError("McpCli release inventory must not contain containers")
    manifest = root / "tools/release-packages.json"
    if manifest.parent.is_symlink() or manifest.is_symlink() or not manifest.is_file():
        raise PipelineError("McpCli requires its tools/release-packages.json package pair manifest")
    document = _read_json(manifest)
    if (not isinstance(document, dict) or set(document) != {"packages"}
            or not isinstance(document["packages"], list) or len(document["packages"]) != len(MCPCLI_PACKAGES)):
        raise PipelineError("McpCli release package manifest must declare the approved package pair")
    expected = {}
    for row in document["packages"]:
        if (not isinstance(row, dict) or set(row) != {"id", "project"}
                or not isinstance(row["id"], str) or row["id"] not in MCPCLI_PACKAGES
                or row["id"] in expected or not isinstance(row["project"], str)):
            raise PipelineError("McpCli release package manifest must declare the approved package pair")
        expected[row["id"]] = row["project"]
    actual = {project.package: project.path for project in projects if project.package}
    if actual != expected:
        raise PipelineError(f"McpCli evaluated release package inventory differs from the approved pair: expected {expected!r}, evaluated {actual!r}")


def require_expected_packages(prepared: PreparedConfig, projects: tuple[Project, ...]) -> None:
    """Require exact set equality with configured expectedPackages when declared."""
    configured = prepared.document.get("expectedPackages")
    if configured is None:
        return
    expected = set(configured)
    actual = {project.package for project in projects if project.package}
    if actual == expected:
        return
    missing = sorted(expected - actual)
    unexpected = sorted(actual - expected)
    details = []
    if missing:
        details.append(f"missing expected packages: {', '.join(missing)}")
    if unexpected:
        details.append(f"unexpected packable packages: {', '.join(unexpected)}")
    raise PipelineError(
        "evaluated release package inventory does not match expectedPackages ("
        + "; ".join(details) + ")"
    )


def validate_package(path: Path, *, identity: str, version: str, sha: str) -> None:
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if len(names) != len(set(names)):
                raise PipelineError("duplicate package member")
            nuspecs = [name for name in names if name.endswith(".nuspec") and "/" not in name]
            if len(nuspecs) != 1:
                raise PipelineError("package must have one root nuspec")
            tree = ET.fromstring(archive.read(nuspecs[0]))
            metadata = next(element for element in tree if element.tag.rsplit("}", 1)[-1] == "metadata")
            elements = {element.tag.rsplit("}", 1)[-1]: element for element in metadata}
            if (elements["id"].text != identity or elements["version"].text != version
                    or elements["repository"].get("commit") != sha):
                raise PipelineError("package identity/version/repository commit mismatch")
    except (OSError, zipfile.BadZipFile, ET.ParseError, KeyError, StopIteration) as error:
        raise PipelineError("invalid release package") from error


def prepare_memories(workspace, repository, sha):
    """Use the frozen pre-adoption inventories without relaxing normal admission."""
    from memories_release import pinned_inputs, require_memories
    from release_state import Git
    require_memories(repository)
    pinned_inputs(Git(workspace), sha)
    solution = "Hexalith.Memories.slnx"
    contained_path(workspace, solution, kind="solution")
    contained_path(workspace, "global.json", kind="global-json")
    return PreparedConfig(workspace, workspace, {"solution": solution}, solution, "global.json",
                          ("references/Hexalith.Builds",))


def require_memories_projects(prepared, projects, sha):
    from memories_release import PLATFORMS, pinned_inputs
    from oci_archive import platform_identity
    from release_state import Git
    packages, containers = pinned_inputs(Git(prepared.root), sha)
    if ({item.package: item.path for item in projects if item.package} != packages
            or {item.container: item.path for item in projects if item.container} != containers
            or any(sorted(platform_identity(platform_for_rid(rid)) for rid in item.runtimes) != PLATFORMS for item in projects if item.container)):
        raise PipelineError("Memories evaluated projects or platforms differ from the pinned inventory")


@contextmanager
def release_environment(prepared, repository, *, memories):
    initialize_submodules(prepared)
    if memories:
        yield
        return
    from module_preparation import accepted_authority, applied, prepare_environment
    with tempfile.TemporaryDirectory(prefix="hexalith-release-preparation-") as temporary:
        authority = accepted_authority(prepared, repository=repository, fetch_tags=True,
                                       delivered_sha=os.environ.get("RELEASE_ACCEPTED_DELIVERED_SHA", ""))
        environment = prepare_environment(prepared, authority, Path(temporary))
        with applied(prepared, authority, environment):
            yield


def render_memories_companion(root, output, version, *, run=subprocess.run):
    """Render on the build runner. The protected verifier never invokes this script."""
    from memories_release import DEPLOYMENT, image_arguments, verify_deployment
    output = output.resolve()
    if output.exists():
        raise PipelineError("Memories companion directory already exists")
    with tempfile.TemporaryDirectory(prefix="hexalith-memories-render-") as temporary:
        deployment = Path(temporary) / DEPLOYMENT
        path = contained_path(root, "tools/render-production-deployment.ps1", kind="renderer")
        arguments = ["pwsh", "-NoLogo", "-NoProfile", "-File", str(path), "-Version", version,
                     "-OutputPath", str(deployment)]
        for parameter, image in image_arguments(version).items():
            arguments.extend(("-" + parameter, image))
        run(arguments, cwd=root, check=True, timeout=120)
        data = deployment.read_bytes()
        verify_deployment(data, version)
        output.mkdir(parents=True)
        (output / DEPLOYMENT).write_bytes(data)


def publish_archives(root: Path, project: Project, work: Path, destination: Path, *,
                     flags: list[str], revision: str, version: str, repository: str,
                     created: str, execute, scratch_prefix: str = "") -> dict:
    """Publish each RID once and verify the assembled graph without altering blobs."""
    path = str(contained_path(root, project.path, kind="project"))
    archives = []
    for runtime in project.runtimes:
        intermediate = work / f"{scratch_prefix}{runtime}.tar.gz"
        execute(["dotnet", "publish", path, "--no-restore", "-t:PublishContainer", "--runtime", runtime,
                 f"-p:TargetFramework={project.framework}", "-p:ContainerRuntimeIdentifiers=",
                 f"-p:ContainerRuntimeIdentifier={runtime}", f"-p:ContainerArchiveOutputPath={intermediate}",
                 *flags], root)
        archives.append((intermediate, platform_for_rid(runtime)))
    combine_archives(archives, destination, revision=revision, version=version,
                     repository=repository, name=project.container, created=created)
    return inspect_archive(destination, revision=revision, version=version, repository=repository,
                           name=project.container, created=created)


@dataclass(frozen=True)
class WorksArtifact:
    """One bounded qualification artifact. No publisher workspace or second pack."""
    plan: bytes
    identity: int
    receipt: object
    evidence: object
    payload: bytes
    checksum: str


def works_plan(inputs, repos, reader):
    from release_state import Git, WORKS_REPOSITORY
    from release_version import compute_version
    from works_release import encode, positive, require

    request = inputs["request"]
    target = request["target"]
    pending = reader.issuing(reader.request_digest)
    issued = {name: pending[name] for name in ("issued", "run", "attempt", "check")}
    require(all(positive(value) for value in issued.values()))
    require(encode(pending) == encode(dict(**issued, issuer="github-actions", ref="refs/heads/main",
            workflow="qualification.yml", event="workflow_dispatch", selector="package-inputs",
            name="custom-package-inputs", request=reader.request_digest, target=target)))
    computed = compute_version(Git(repos / "Works"), reader.plugins,
                               repository=WORKS_REPOSITORY, sha=target["product"])
    require(computed["no-version"] == "false" and computed["last-tag"] == request["predecessor"]["tag"]
            and computed["version"] == request["version"] == inputs["fixtureVersion"])
    return encode(dict(request=reader.request_digest, inputs=reader.inputs_digest, issued=issued, version=computed))


def seal_works(plan, receipt, evidence, reader):
    """Wrap the independently collected files once, while the private job still exists."""
    from works_release import PACKAGES, digest, encode, positive, require, strict_json
    from works_staging import receive

    report = receive(receipt, evidence)
    pending = strict_json(plan)
    version = pending["version"]["version"]
    require(report["request"] == pending["request"] and report["inputs"] == pending["inputs"]
            and report["version"] == version)
    manifest = dict(sha=report["product"], version=version, containers=[],
                    packages=[dict(id=p, path=f"packages/{p}.{version}.nupkg") for p in PACKAGES])
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("release-manifest.json", encode(manifest))
        archive.writestr("report.json", evidence.report)
        archive.writestr("release-artifacts.sha256", evidence.ledger)
        for name, body in sorted(evidence.archives.items()):
            archive.writestr("packages/" + name, body)
    data = stream.getvalue()
    checksum = "sha256:" + digest(data)
    identity = reader.artifact_id(pending["issued"], receipt, checksum)
    require(positive(identity))
    return WorksArtifact(plan, identity, receipt, evidence, data, checksum)


def build_release(prepared: PreparedConfig, output: Path, *, version: str, sha: str,
                  repository: str, clock=utc_second, memories=False, works=None) -> dict:
    if works is not None:
        from works_release import Create, require
        require(type(works) is Create)
        return works.transfer(sha, version, repository=repository, prepared=prepared, output=output, memories=memories)
    # One publisher-owned instant for every project, image and RID: discovery,
    # restore, build, pack and each publish receive the same global property.
    created = publisher_created(clock)
    flags = [*release_flags(version, sha, repository), f"-p:ContainerProvenanceCreated={created}",
             "-p:ContainerGenerateLabelsImageCreated=false"]
    if memories:
        flags.extend(("-p:ContainerRegistry=", f"-p:ContainerProvenanceSourceSha={sha}",
                      f"-p:ContainerProvenanceReleaseVersion={version}",
                      f"-p:MemoriesApprovedProvenanceTargets={TARGETS.parents[2] / 'Props/ContainerProvenance.targets'}"))
    mcpcli = repository.casefold() == MCPCLI_REPOSITORY.casefold()
    if mcpcli and prepared.solution == "none":
        raise PipelineError("McpCli release requires a solution containing the approved package pair")
    if prepared.solution == "none" and prepared.document.get("expectedPackages"):
        raise PipelineError("expectedPackages must be empty when solution is none")
    output = output.resolve()
    if output.exists():
        raise PipelineError("release payload directory already exists")
    output.mkdir(parents=True)
    manifest = {"sha": sha, "version": version, "packages": [], "containers": []}
    if prepared.solution != "none":
        with release_environment(prepared, repository, memories=memories):
            from build_projects import preflight
            preflight(prepared)
            projects = (discover_projects(prepared, flags, memories=True) if memories
                        else discover_projects(prepared, flags))
            if memories:
                require_memories_projects(prepared, projects, sha)
            if mcpcli:
                require_mcpcli_packages(prepared.root, projects)
            require_expected_packages(prepared, projects)
            solution = str(contained_path(prepared.root, prepared.document["solution"], kind="solution"))
            runtimes = sorted({runtime for project in projects for runtime in project.restore_runtimes})
            # Prepare every selected container's assets in the one audited restore;
            # SDK default/container-specific RIDs need not appear in RuntimeIdentifiers.
            # Literal quotes preserve a list through MSBuild's command-line parser.
            restore_flags = ['-p:RuntimeIdentifiers="' + ";".join(runtimes) + '"'] if runtimes else []
            audited_command(["dotnet", "restore", solution, *flags, *restore_flags], prepared.root, version)
            audited_command(["dotnet", "build", solution, "--no-restore", *flags], prepared.root, version)
            from build_projects import build_declared
            build_declared(prepared, flags, lambda arguments, root: audited_command(arguments, root, version))
            with tempfile.TemporaryDirectory(prefix="hexalith-release-publish-") as temporary:
                work = Path(temporary)
                for index, project in enumerate(projects):
                    path = str(contained_path(prepared.root, project.path, kind="project"))
                    if project.package:
                        package_dir = work / f"package-{index}"
                        audited_command(["dotnet", "pack", path, "--no-build", "--no-restore", "--output", str(package_dir),
                                         *flags], prepared.root, version)
                        payloads = list(package_dir.iterdir()) if package_dir.is_dir() else []
                        if len(payloads) != 1 or payloads[0].suffix != ".nupkg" or not payloads[0].is_file():
                            raise PipelineError("expected exactly one versioned package per selected project")
                        validate_package(payloads[0], identity=project.package, version=version, sha=sha)
                        destination = output / "packages" / f"{project.package}.{version}.nupkg"
                        destination.parent.mkdir(exist_ok=True)
                        destination.write_bytes(payloads[0].read_bytes())
                        item = {"id": project.package, "path": destination.relative_to(output).as_posix()}
                        if project.verify_published:
                            item["verifyPublishedPackage"] = True
                        manifest["packages"].append(item)
                    if project.container:
                        destination = output / "containers" / f"container-{index}.tar"
                        destination.parent.mkdir(exist_ok=True)
                        if destination.exists():
                            raise PipelineError("conflicting container archive filename")
                        publish_archives(prepared.root, project, work, destination,
                                         flags=flags, revision=sha, version=version, repository=repository,
                                         created=created, scratch_prefix=f"container-{index}-",
                                         execute=lambda arguments, root: audited_command(arguments, root, version))
                        manifest["containers"].append({"name": project.container, "path": destination.relative_to(output).as_posix()})
    manifest["packages"].sort(key=lambda value: value["id"])
    manifest["containers"].sort(key=lambda value: value["name"])
    expected = {value["path"] for kind in ("packages", "containers") for value in manifest[kind]}
    actual = {path.relative_to(output).as_posix() for path in output.rglob("*") if path.is_file()}
    if actual != expected:
        raise PipelineError("release inventory does not match produced payload")
    (output / "release-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def require_memories_preparation(environment, repository, sha):
    from memories_release import PRODUCTION_WORKFLOW, REHEARSAL_WORKFLOW, require_memories
    require_memories(repository)
    caller = environment.get("GITHUB_WORKFLOW_REF")
    production = f"{repository}/{PRODUCTION_WORKFLOW}@refs/heads/main"
    rehearsal = f"{repository}/{REHEARSAL_WORKFLOW}@refs/heads/main"
    if (environment.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or environment.get("GITHUB_REF") != "refs/heads/main"
            or environment.get("GITHUB_SHA") != sha
            or caller not in (production, rehearsal)
            or any(environment.get(key) for key in ("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_URL",
                   "NUGET_API_KEY", "REGISTRY_PASSWORD", "HEXALITH_ZOT_API_KEY"))):
        raise PipelineError("Memories preparation requires its main dispatch without publication credentials")
    # The flag denies real publication. Its value grants no authority to the
    # separately scoped, read-only qualification workflow.
    if caller == production and environment.get("RELEASE_SWITCH") != "true":
        raise PipelineError("Memories publication preparation is disabled")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", choices=("prepare", "build"), default="build")
    args = parser.parse_args()
    try:
        if sys.version_info < (3, 12):
            raise PipelineError("Python 3.12 or later is required")
        workspace = Path(os.environ["GITHUB_WORKSPACE"])
        repository, sha = os.environ["GITHUB_REPOSITORY"], os.environ["RELEASE_SHA"]
        # Checkout is explicitly frozen by the composite; never trust a moved workspace.
        actual = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=workspace, text=True).strip()
        if actual != sha:
            raise PipelineError("release checkout does not match frozen source SHA")
        memories = os.environ.get("RELEASE_MEMORIES", "false")
        if memories not in {"true", "false"}:
            raise PipelineError("invalid Memories release preparation selector")
        memories = memories == "true"
        if memories:
            from memories_release import artifact_names, production_protection, prove_current_source
            from release_draft import DraftApi
            require_memories_preparation(os.environ, repository, sha)
            prepared = prepare_memories(workspace, repository, sha)
        else:
            prepared = prepare_config(workspace, repository=repository,
                                      module_root=os.environ.get("RELEASE_MODULE_ROOT", ""))
        if args.phase == "prepare":
            result = {"solution": prepared.solution, "global-json": prepared.global_json}
            if memories:
                api = DraftApi(repository, os.environ.get("GITHUB_TOKEN", ""),
                               os.environ.get("GITHUB_API_URL", "https://api.github.com"))
                prove_current_source(api, sha)
                production_protection(api)
                attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
                primary, companion, _ = artifact_names(attempt)
                result.update({"artifact-name": primary, "companion-name": companion, "artifact-attempt": attempt})
            publish_outputs(result)
        else:
            build_release(prepared, Path(os.environ["RELEASE_OUTPUT"]), version=os.environ["RELEASE_VERSION"],
                          sha=sha, repository=repository, memories=memories)
            if memories:
                render_memories_companion(prepared.root, Path(os.environ["RELEASE_COMPANION_OUTPUT"]),
                                          os.environ["RELEASE_VERSION"])
        return 0
    except (ConfigError, OciError, OSError, KeyError, ValueError, subprocess.CalledProcessError) as error:
        print(error, file=sys.stderr)
        return getattr(error, "returncode", 1)


if __name__ == "__main__":
    raise SystemExit(main())
