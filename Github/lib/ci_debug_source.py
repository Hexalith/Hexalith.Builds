"""One isolated hosted Debug/source test graph. Never changes the Release workspace."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import tempfile

from ci_config import _read_json
from ci_pipeline import (PipelineError, build_flags, initialize_submodules, run_command,
                         test_flags, test_runner)


def git(root: Path, *args: str) -> str:
    return run_command(["git", "-c", "submodule.recurse=false", *args], root, capture=True).strip()


def revision(root: Path) -> str:
    value = git(root, "rev-parse", "--verify", "HEAD^{commit}")
    if len(value) != 40 or any(char not in "0123456789abcdef" for char in value):
        raise PipelineError("expected an exact Git source commit")
    return value


def direct_gitlink(workspace: Path, relative: str, *, checked_out: bool = True) -> str:
    """Verify the committed declaration, stage-zero gitlink, contained root and exact HEAD."""
    local = workspace / relative
    if local.resolve() != local or not local.is_relative_to(workspace):
        raise PipelineError(f"{relative}: direct submodule path is not contained")
    output = git(workspace, "config", "-z", "--blob", "HEAD:.gitmodules", "--get-regexp", r"^submodule\..*\.path$")
    paths = [record.partition("\n")[2] for record in output.split("\0") if record]
    if paths.count(relative) != 1:
        raise PipelineError(f"{relative}: no unique committed direct submodule declaration")
    entry = git(workspace, "--literal-pathspecs", "ls-tree", "-z", "HEAD", "--", relative).removesuffix("\0")
    fields, _, name = entry.partition("\t")
    mode, kind, expected = fields.split() if len(fields.split()) == 3 else ("", "", "")
    index = git(workspace, "--literal-pathspecs", "ls-files", "-z", "--stage", "--", relative).removesuffix("\0")
    if (mode != "160000" or kind != "commit" or name != relative
            or index != f"160000 {expected} 0\t{relative}" or len(expected) != 40):
        raise PipelineError(f"{relative}: committed direct gitlink and index mismatch")
    if checked_out:
        require_checkout(local, expected)
    return expected


def require_checkout(root: Path, expected: str) -> None:
    if (not root.is_dir() or root.resolve() != root
            or git(root, "rev-parse", "--show-toplevel") != str(root)
            or revision(root) != expected
            or git(root, "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=all")):
        raise PipelineError(f"{root}: not a clean, exact checkout of {expected}")


def git_clone(source: Path, destination: Path, commit: str) -> None:
    run_command(["git", "-c", "core.hooksPath=/dev/null", "-c", "submodule.recurse=false",
                 "clone", "--quiet", "--shared", "--no-checkout", "--", str(source), str(destination)],
                destination.parent)
    run_command(["git", "-c", "core.hooksPath=/dev/null", "-c", "submodule.recurse=false",
                 "checkout", "--quiet", "--detach", commit], destination)
    require_checkout(destination, commit)


def owned_project(path: Path, root: Path, dependencies: dict[Path, str]) -> Path:
    if path.resolve() != path or not path.is_file() or path.suffix != ".csproj":
        raise PipelineError(f"unproven Debug project reference: {path}")
    owner = next((base for base in dependencies if path.is_relative_to(base)), root)
    if not path.is_relative_to(owner):
        raise PipelineError(f"Debug project reference escapes its declared checkout: {path}")
    entry = git(owner, "--literal-pathspecs", "ls-tree", "HEAD", "--", path.relative_to(owner).as_posix())
    if not entry.startswith(("100644 blob ", "100755 blob ")):
        raise PipelineError(f"Debug project reference is not committed in a declared checkout: {path}")
    return owner


def evaluation(root: Path, project: Path, flags: list[str], framework: str = "") -> tuple[dict, set[Path]]:
    arguments = ["dotnet", "msbuild", str(project), "-nologo", "-verbosity:quiet", *flags,
                 "-getProperty:Configuration,UseHexalithProjectReferences,IsTestProject,XunitTestProject,"
                 "TargetFramework,TargetFrameworks,ProjectAssetsFile,PackageId,NETCoreSdkVersion",
                 "-getItem:ProjectReference"]
    if framework:
        arguments.append(f"-p:TargetFramework={framework}")
    try:
        result = json.loads(run_command(arguments, root, capture=True))
        properties, items = result["Properties"], result["Items"]["ProjectReference"]
        if not isinstance(properties, dict) or not isinstance(items, list):
            raise ValueError("invalid MSBuild graph")
        refs = {Path(item["FullPath"]) for item in items}
        return properties, refs
    except (ValueError, KeyError, TypeError) as error:
        raise PipelineError(f"{project}: could not read evaluated source graph") from error


def debug_flags(flags: list[str], artifacts: Path) -> list[str]:
    return [flag for flag in flags if not flag.startswith(("-p:Configuration=", "-p:UseHexalithProjectReferences="))] + [
        "-p:Configuration=Debug", "-p:UseHexalithProjectReferences=true",
        "-p:UseNuGetDeps=false", "-p:UseArtifactsOutput=true", f"-p:ArtifactsPath={artifacts}"]


def graph_references(root: Path, project: Path, flags: list[str], *, debug: bool) -> tuple[dict, set[Path]]:
    outer, refs = evaluation(root, project, flags)
    frameworks = [entry.strip() for entry in outer["TargetFrameworks"].split(";") if entry.strip()]
    configuration, enabled = ("Debug", "true") if debug else ("Release", "false")
    mode = "Debug/source" if debug else "Release/package"
    keys = ("Configuration", "UseHexalithProjectReferences", "NETCoreSdkVersion")
    if debug:
        keys += ("ProjectAssetsFile", "PackageId")
    for framework in frameworks:
        inner, references = evaluation(root, project, flags, framework)
        if any(inner[key] != outer[key] for key in keys):
            raise PipelineError(f"{project}: ambiguous {mode} framework identity")
        refs |= references
    if (outer["Configuration"] != configuration or outer["UseHexalithProjectReferences"].lower() != enabled
            or not re.fullmatch(r"11\.0\.1[0-9]{2}", outer["NETCoreSdkVersion"])):
        raise PipelineError(f"{project}: expected evaluated SDK 11.0.1xx {mode} graph")
    return outer, refs


def evaluate_graph(root: Path, test: Path, dependencies: dict[Path, str], artifacts: Path,
                   flags: list[str]) -> dict[Path, tuple[set[Path], Path, str]]:
    """Prove the selected path identities before NuGet can traverse any edge."""
    pending = [test]
    graph = {}
    while pending:
        project = pending.pop()
        if project in graph:
            continue
        owned_project(project, root, dependencies)
        outer, refs = graph_references(root, project, flags, debug=True)
        assets = Path(outer["ProjectAssetsFile"])
        if assets.resolve() != assets or not assets.is_relative_to(artifacts) or assets.name != "project.assets.json":
            raise PipelineError(f"{project}: Debug restore outputs are not isolated")
        if any(assets == value[1] for value in graph.values()):
            raise PipelineError(f"{project}: Debug projects share a restore output")
        graph[project] = (refs, assets, outer["PackageId"])
        pending.extend(sorted(refs))
    return graph


def prove_source_selection(root: Path, test: Path, graph: dict, dependencies: dict[Path, str],
                           *, has_source_only: bool) -> None:
    """The Debug graph must really select source that the Release/package graph doesn't."""
    selected = {project for project in graph if any(project.is_relative_to(owner) for owner in dependencies)}
    if has_source_only and not selected:
        raise PipelineError("unproven Debug/source graph: no direct dependency selected as source")
    # A self-contained fixture can prove an in-repo source edge instead. Compare
    # reachable projects, not merely the test root's immediate references.
    expected = selected or (graph.keys() - {test})
    package_projects: set[Path] = set()
    pending = [test]
    flags = build_flags()
    while pending:
        project = pending.pop()
        if project in package_projects:
            continue
        owned_project(project, root, dependencies)
        package_projects.add(project)
        _, refs = graph_references(root, project, flags, debug=False)
        pending.extend(sorted(refs))
    if not expected - package_projects:
        raise PipelineError("unproven Debug/source graph: no source-selected project reference")


def verify_restore(graph: dict, dependencies: dict[Path, str]) -> None:
    """Every evaluated reference is a restore project at the same path, never a package fallback."""
    source_ids = {row[2].casefold() for project, row in graph.items()
                  if any(project.is_relative_to(dependency) for dependency in dependencies)}
    for project, (references, path, _) in graph.items():
        assets = _read_json(path)
        try:
            restore = assets["project"]["restore"]
            if Path(restore["projectPath"]) != project:
                raise ValueError("restore project identity mismatch")
            direct = {Path(reference["projectPath"])
                      for target in restore["frameworks"].values()
                      for reference in target.get("projectReferences", {}).values()}
            libraries = assets["libraries"]
            restored = {Path(os.path.normpath(project.parent / entry["msbuildProject"]))
                        for entry in libraries.values() if entry["type"] == "project"}
            packages = {key.split("/", 1)[0].casefold() for key, entry in libraries.items() if entry["type"] == "package"}
            if direct != references or not references <= restored or not restored <= graph.keys() or packages & source_ids:
                raise ValueError("restore selected a different project/package graph")
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise PipelineError(f"{project}: unproven Debug restore identities: {error}") from error


@contextmanager
def isolated_msbuild():
    variables = {"DOTNET_CLI_USE_MSBUILD_SERVER": "0", "MSBUILDDISABLENODEREUSE": "1"}
    previous = {key: os.environ.get(key) for key in variables}
    os.environ.update(variables)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def qualify(prepared, *, hosted_only: bool = True) -> None:
    from ci_rollout import hosted_linux, job_directory
    if hosted_only:
        hosted_linux()
    settings = prepared.document["tests"]["debugSource"]
    workspace = prepared.workspace
    sha = revision(workspace)
    require_checkout(workspace, sha)
    if hosted_only and sha != os.environ.get("GITHUB_SHA"):
        raise PipelineError("Debug/source requires the hosted job's exact source commit")
    source_only = tuple((prepared.root / path).relative_to(workspace).as_posix()
                        for path in settings["submodules"])
    if any(path in prepared.submodules for path in source_only):
        raise PipelineError("Debug/source dependencies must not duplicate normal submodules")
    for path in source_only:
        direct_gitlink(workspace, path, checked_out=False)
    exact = {path: direct_gitlink(workspace, path) for path in prepared.submodules}
    with (tempfile.TemporaryDirectory(prefix="hexalith-debug-source-", dir=job_directory(workspace)) as temporary,
          isolated_msbuild()):
        private = Path(temporary)
        checkout = private / "source"
        git_clone(workspace, checkout, sha)
        if not hosted_only:
            exact.update({path: direct_gitlink(workspace, path) for path in source_only})
        for path, commit in exact.items():
            (checkout / path).parent.mkdir(parents=True, exist_ok=True)
            git_clone(workspace / path, checkout / path, commit)
        root = checkout / prepared.root.relative_to(workspace)
        if hosted_only and source_only:
            # Git resolves repository-relative URLs against the original remote,
            # not the local object donor. Never materialize source-only paths in
            # the ordinary Release/package checkout.
            upstream = git(workspace, "config", "--get", "remote.origin.url")
            if not upstream.startswith("https://github.com/"):
                raise PipelineError("hosted Debug/source requires the GitHub checkout origin")
            git(checkout, "remote", "set-url", "origin", upstream)
            initialize_submodules(replace(prepared, workspace=checkout, root=root, submodules=source_only))
            exact.update({path: direct_gitlink(checkout, path) for path in source_only})
        dependencies = {checkout / path: exact[path] for path in exact}
        test = root / settings["testProject"]
        runner = test_runner(root)
        if runner != "Microsoft.Testing.Platform":
            raise PipelineError("Debug/source requires Microsoft.Testing.Platform")
        artifacts = private / "artifacts"
        flags = debug_flags(build_flags(), artifacts)
        graph = evaluate_graph(root, test, dependencies, artifacts, flags)
        prove_source_selection(root, test, graph, dependencies, has_source_only=bool(source_only))
        run_command(["dotnet", "restore", str(test), *flags], root)
        verify_restore(graph, dependencies)
        if evaluate_graph(root, test, dependencies, artifacts, flags) != graph:
            raise PipelineError("restored MSBuild project references differ from the preflight graph")
        # A standard test SDK can set IsTestProject through a NuGet import, so
        # evaluate it only after the independent private restore has succeeded.
        metadata, _ = evaluation(root, test, flags)
        frameworks = [entry.strip() for entry in metadata["TargetFrameworks"].split(";") if entry.strip()]
        targets = [evaluation(root, test, flags, framework)[0] for framework in frameworks] or [metadata]
        if not all(values["IsTestProject"].lower() == "true" for values in targets):
            raise PipelineError("Debug/source must select a real post-restore test project")
        xunit = all(values["XunitTestProject"].lower() == "true" for values in targets)
        run_command(["dotnet", "build", str(test), "--no-restore", *flags], root)
        verify_restore(graph, dependencies)
        arguments = debug_flags(test_flags(runner), artifacts)
        if xunit:
            arguments.extend(("--stop-on-fail", "off"))
        run_command(["dotnet", "test", "--project", str(test), "--no-build", "--no-restore", *arguments], root)
        print(f"Qualified complete Debug/source project {settings['testProject']} at {sha} "
              f"with {len(graph)} evaluated and restored projects.", flush=True)
