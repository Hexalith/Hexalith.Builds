#!/usr/bin/env python3
"""Validate and execute README package samples against an isolated same-source NuGet feed."""

from __future__ import annotations

from dataclasses import dataclass, replace
import difflib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
import tempfile
import zipfile
from xml.etree import ElementTree
from xml.sax.saxutils import escape as xml_escape

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import product_validation as product
from release_build import discover_projects, require_expected_packages
from ci_pipeline import PipelineError, README_TFM, SDK_VERSION, contained_path
from docs_markdown import FencedBlock, INLINE_CODE_RE, PROMPT_PREFIX, is_prompt, scan_markdown

UPSTREAM = "https://api.nuget.org/v3/index.json"
DOTNET_TIMEOUT = 180
INSTALL_FENCE_LANGS = frozenset({"sh", "bash", "shell", "pwsh", "powershell", "console"})
DOTNET_ADD_PACKAGE_RE = re.compile(
    r"\bdotnet\s+(?:add\s+(?:[^\s;&|]+\s+)?package|package\s+add)\s+([A-Za-z0-9][A-Za-z0-9_.-]*)"
)
DOTNET_NEW_CONSOLE_RE = re.compile(
    r"\bdotnet\s+new\s+console\b[^\n;&|]*(?:--name|-n)\s+([A-Za-z_][A-Za-z0-9_.-]*)"
)


class SampleError(Exception):
    """Structured error carrying a documentation standard rule ID and location."""

    def __init__(self, rule: str, message: str, *, file: str = "", line: int = 1):
        self.rule = rule
        self.message = message
        self.file = file
        self.line = line
        prefix = f"{file}:{line}: " if file else ""
        super().__init__(f"{prefix}{rule}: {message}")


@dataclass(frozen=True)
class SampleGroup:
    source_file: str
    section: str
    line: int
    install_packages: tuple[str, ...]
    consumer_name: str
    type_blocks: tuple[FencedBlock, ...]
    program_block: FencedBlock
    expected_output: str
    has_prompt: bool = False
    owner_package_id: str | None = None


def extract_section(markdown: str, heading_name: str, *, source_file: str = "README.md"):
    """Read the selected heading and its fences, preserving the shared scanner's context."""
    target = " ".join(heading_name.lstrip("# ").casefold().split())
    heading = None
    blocks = []
    active = False
    for item in scan_markdown(markdown):
        if isinstance(item, FencedBlock):
            if active:
                if not item.closed:
                    raise SampleError("D-QUICKSTART", "unclosed code fence in sample section",
                                      file=source_file, line=item.line)
                blocks.append(item)
        elif item.heading:
            if heading and item.heading.level <= heading.level:
                active = False
            if item.sections[-1] == target:
                if heading:
                    raise SampleError("D-QUICKSTART", "duplicate sample section", file=source_file, line=item.line)
                if target == "usage" and item.heading.level != 2:
                    raise SampleError("D-QUICKSTART", "use a level-two Usage heading", file=source_file, line=item.line)
                heading = item.heading
                active = True
    if not heading:
        raise SampleError("D-QUICKSTART", f"required sample section '{heading_name}' not found", file=source_file)
    return heading, blocks


def _prompt(block: FencedBlock, source_file: str) -> bool:
    if not is_prompt(block):
        return False
    if block.language != "text":
        raise SampleError("D-PROMPT", "prompt block must use a 'text' code fence", file=source_file, line=block.line)
    if block.first_nonempty != PROMPT_PREFIX or len(block.content.splitlines()) > 10:
        raise SampleError("D-PROMPT", f"use at most ten lines starting with '{PROMPT_PREFIX}' on its own line",
                          file=source_file, line=block.line)
    return True


def _commands(block: FencedBlock):
    for line in block.content.splitlines():
        visible = INLINE_CODE_RE.sub(" ", line).split("#", 1)[0]
        for command in re.split(r"&&|;|\|\|", visible):
            command = command.strip().removeprefix("$ ")
            if command:
                yield command


def extract_samples(
    markdown: str,
    *,
    source_file: str = "README.md",
    is_root: bool = True,
    section: str | None = None,
    owner_package_id: str | None = None,
) -> list[SampleGroup]:
    """Validate and extract AD-9 sample groups (csharp+ followed directly by one non-prompt text block)."""
    section_name = section if section is not None else ("Use the package" if is_root else "Usage")
    heading, blocks = extract_section(markdown, section_name, source_file=source_file)
    groups = []
    installs = {}
    consumer_name = "SampleConsumer"
    code = []
    pending_install = None

    for block in blocks:
        if _prompt(block, source_file):
            if code or pending_install or not groups:
                raise SampleError("D-PROMPT", "place the prompt after the expected-output text block",
                                  file=source_file, line=block.line)
            if groups[-1].has_prompt:
                raise SampleError("D-PROMPT", "expected at most one quickstart prompt block after sample output",
                                  file=source_file, line=block.line)
            groups[-1] = replace(groups[-1], has_prompt=True)
        elif block.language == "csharp":
            code.append(block)
            pending_install = None
        elif code:
            if block.language != "text":
                raise SampleError("D-QUICKSTART", "expected a 'text' output fence directly after consecutive csharp blocks",
                                  file=source_file, line=block.line)
            if not block.content.strip():
                raise SampleError("D-QUICKSTART", "expected-output text block cannot be empty",
                                  file=source_file, line=block.line)
            groups.append(SampleGroup(
                source_file=source_file, section=heading.title, line=code[0].line,
                install_packages=tuple(installs.values()), consumer_name=consumer_name,
                type_blocks=tuple(code[:-1]), program_block=code[-1], expected_output=block.content,
                owner_package_id=owner_package_id,
            ))
            code = []
            installs = {}
            consumer_name = "SampleConsumer"
        elif block.language in INSTALL_FENCE_LANGS:
            pending_install = block.line
            for command in _commands(block):
                if match := DOTNET_NEW_CONSOLE_RE.match(command):
                    consumer_name = match[1]
                if match := DOTNET_ADD_PACKAGE_RE.match(command):
                    installs.setdefault(match[1].casefold(), match[1])
        else:
            raise SampleError("D-QUICKSTART", "expected exactly one 'text' output block after csharp blocks",
                              file=source_file, line=block.line)
    if code:
        raise SampleError("D-QUICKSTART", "missing expected-output 'text' block directly after csharp blocks",
                          file=source_file, line=code[-1].line)
    if not groups:
        raise SampleError("D-QUICKSTART", f"no csharp sample block found in section '{heading.title}'",
                          file=source_file, line=heading.line)
    if pending_install:
        raise SampleError("D-QUICKSTART", "trailing install fence has no following csharp sample block",
                          file=source_file, line=pending_install)
    return groups


def write_isolated_nuget_config(
    config_path: Path, feed_dir: Path, cache_dir: Path, feed_versions: dict[str, str], upstream: str = UPSTREAM,
) -> None:
    """Exact local IDs outrank the upstream wildcard, including for transitive packages."""
    if "://" not in upstream:
        # A relative directory belongs to the caller, not the temporary consumer.
        upstream = str(Path(upstream).resolve())
    config = ElementTree.Element("configuration")
    sources = ElementTree.SubElement(config, "packageSources")
    ElementTree.SubElement(sources, "clear")
    ElementTree.SubElement(sources, "add", key="local-sample-feed", value=str(feed_dir.resolve()))
    ElementTree.SubElement(sources, "add", key="upstream", value=upstream)
    mapping = ElementTree.SubElement(config, "packageSourceMapping")
    local = ElementTree.SubElement(mapping, "packageSource", key="local-sample-feed")
    for package_id in sorted(feed_versions):
        ElementTree.SubElement(local, "package", pattern=package_id)
    external = ElementTree.SubElement(mapping, "packageSource", key="upstream")
    ElementTree.SubElement(external, "package", pattern="*")
    ElementTree.SubElement(ElementTree.SubElement(config, "fallbackPackageFolders"), "clear")
    settings = ElementTree.SubElement(config, "config")
    ElementTree.SubElement(settings, "add", key="globalPackagesFolder", value=str(cache_dir.resolve()))
    ElementTree.indent(config)
    ElementTree.ElementTree(config).write(config_path, encoding="utf-8", xml_declaration=True)


def write_consumer_project(
    consumer_dir: Path,
    sample: SampleGroup,
    tfm: str,
    package_refs: list[tuple[str, str]],
    feed_dir: Path,
    cache_dir: Path,
    feed_versions: dict[str, str],
    upstream: str = UPSTREAM,
) -> tuple[Path, Path]:
    """Materialize an isolated consumer project from an extracted AD-9 sample group."""
    if tfm != README_TFM:
        raise ValueError(f"README samples require {README_TFM}")
    consumer_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    nuget_config = consumer_dir / "NuGet.Config"
    write_isolated_nuget_config(nuget_config, feed_dir, cache_dir, feed_versions, upstream)

    for index, block in enumerate(sample.type_blocks, start=1):
        type_file = consumer_dir / f"SampleTypes{index}.cs"
        type_file.write_text(block.content + "\n", encoding="utf-8")

    program_file = consumer_dir / "Program.cs"
    program_file.write_text(sample.program_block.content + "\n", encoding="utf-8")

    refs_xml = "\n".join(
        f'    <PackageReference Include="{xml_escape(pkg_id)}" Version="[{xml_escape(ver)}]" />'
        for pkg_id, ver in package_refs
    )
    csproj = consumer_dir / f"{sample.consumer_name}.csproj"
    csproj.write_text(
        '<Project Sdk="Microsoft.NET.Sdk">\n'
        "  <PropertyGroup>\n"
        "    <OutputType>Exe</OutputType>\n"
        f"    <TargetFramework>{xml_escape(tfm)}</TargetFramework>\n"
        "    <ImplicitUsings>enable</ImplicitUsings>\n"
        "    <Nullable>enable</Nullable>\n"
        "    <RestoreIgnoreFailedSources>false</RestoreIgnoreFailedSources>\n"
        "  </PropertyGroup>\n"
        "  <ItemGroup>\n"
        f"{refs_xml}\n"
        "  </ItemGroup>\n"
        "</Project>\n",
        encoding="utf-8",
    )
    return csproj, nuget_config


def compare_stdout_lines(actual: str, expected: str) -> str | None:
    """Compare stdout and expected output strictly line by line; return unified diff on mismatch."""
    actual_lines = actual.replace("\r\n", "\n").splitlines()
    expected_lines = expected.replace("\r\n", "\n").splitlines()
    if actual_lines == expected_lines:
        return None
    diff = difflib.unified_diff(
        expected_lines,
        actual_lines,
        fromfile="expected",
        tofile="actual",
        lineterm="",
    )
    return "\n".join(diff)


def resolve_sample_references(
    sample: SampleGroup,
    feed_versions: dict[str, str],
) -> list[tuple[str, str]]:
    """Select exact (packageId, version) pairs from the isolated feed for a sample consumer."""
    by_folded = {pkg_id.casefold(): (pkg_id, ver) for pkg_id, ver in feed_versions.items()}
    if sample.install_packages:
        refs = []
        for req in sample.install_packages:
            match = by_folded.get(req.casefold())
            if match is None:
                raise SampleError(
                    "D-QUICKSTART",
                    f"sample installs '{req}' which is not present in the isolated local feed",
                    file=sample.source_file,
                    line=sample.line,
                )
            refs.append(match)
        return refs

    if sample.owner_package_id is not None:
        match = by_folded.get(sample.owner_package_id.casefold())
        if match is None:
            raise SampleError(
                "D-PACKAGE",
                f"package '{sample.owner_package_id}' is missing from the isolated local feed",
                file=sample.source_file,
                line=sample.line,
            )
        return [match]

    return sorted(feed_versions.items())


def archive_readme(archive: Path, identity: str, version: str, source: Path) -> bool:
    """Check the selected member, returning whether this is a tool package."""
    with zipfile.ZipFile(archive) as package:
        names = package.namelist()
        specs = [name for name in names if name.lower().endswith(".nuspec")]
        if len(specs) != 1 or "/" in specs[0]:
            raise ValueError(f"{identity}: expected exactly one root nuspec")
        manifest = ElementTree.fromstring(package.read(specs[0]))
        for node in manifest.iter():
            node.tag = node.tag.split("}")[-1]
        if manifest.tag != "package" or len(manifest.findall("metadata")) != 1:
            raise ValueError(f"{identity}: invalid nuspec metadata")
        metadata = manifest.find("metadata")

        def field(name):
            entries = metadata.findall(name)
            if len(entries) != 1 or not entries[0].text:
                raise ValueError(f"{identity}: missing or ambiguous {name}")
            return entries[0].text

        if field("id") != identity or field("version") != version:
            raise ValueError(f"{identity}: unexpected package identity or version")
        selected = field("readme").replace("\\", "/")
        matches = [name for name in names if name.replace("\\", "/").casefold() == selected.casefold()]
        if (matches != [selected] or not selected.lower().endswith(".md")
                or any(part in ("", ".", "..") for part in selected.split("/"))):
            raise ValueError(f"{identity}: missing or ambiguous README member {selected}")

        def normalize(data):
            return data.decode("utf-8-sig").replace("\r\n", "\n")

        if normalize(package.read(selected)) != normalize(source.read_bytes()):
            raise ValueError(f"{identity}: packed README differs from {source}")
        return any(node.get("name", "").casefold() == "dotnettool"
                   for node in metadata.findall("packageTypes/packageType"))


def pack(prepared, feed: Path, version: str):
    """Reuse the Release project inventory and package existing stage-2 outputs."""
    projects = discover_projects(prepared, list(product.FLAGS))
    require_expected_packages(prepared, projects)
    # A missing solution project would otherwise leave its ID eligible for
    # wildcard resolution from upstream. Check the module's release inventory
    # before building the mapping, including projects outside src/.
    inventory = {project.package: project.path for project in projects if project.package}
    for relative in ("tools/release-packages.json", "eng/release-packages.json"):
        manifest = prepared.root / relative
        if manifest.exists() or manifest.is_symlink():
            document = product.read_json(product.source_path(prepared.root, relative, ".json"))
            rows = [{"id": row["id"], "project": row["project"]} for row in document["packages"]]
            verified = product.package_rows(prepared.root, {"packages": rows})
            if {row["id"]: row["project"] for row in verified} != inventory:
                raise ValueError(f"{relative}: evaluated packages differ from the release inventory")
    feed.mkdir()
    sources = {}
    for project in projects:
        if not project.package:
            continue
        path = contained_path(prepared.root, project.path, kind="project")
        readme = path.with_name("README.md")
        if not readme.exists() and not readme.is_symlink():
            readme = prepared.root / "README.md"
        if readme.is_symlink() or not readme.is_file():
            raise ValueError(f"{project.path}: missing regular source README")
        sources[project.package] = readme
        product.run_command(["dotnet", "pack", str(path), "--no-build", "--no-restore", "-o", str(feed),
                             f"-p:Version={version}", f"-p:PackageVersion={version}",
                             f"-p:MinVerVersionOverride={version}", *product.FLAGS],
                            prepared.root, dict(os.environ), timeout=DOTNET_TIMEOUT)

    expected = {f"{name}.{version}.nupkg" for name in sources}
    if not expected or expected != {p.name for p in feed.glob("*.nupkg")}:
        raise ValueError(f"missing or unexpected packages in sample feed, expected {sorted(expected)}")
    tools = set()
    for name, source in sources.items():
        archive = feed / f"{name}.{version}.nupkg"
        if archive_readme(archive, name, version, source):
            tools.add(name)
        print(json.dumps(dict(package=name, version=version, source=source.relative_to(prepared.root).as_posix(),
                              sha256=product.digest(archive))))
    return sources, tools


def samples(root, sources, tools):
    pages = [(root / "README.md", None)]
    pages.extend((source, name) for name, source in sources.items() if source != root / "README.md")
    for page, owner in pages:
        if page.is_symlink() or not page.is_file():
            raise ValueError(f"missing regular README: {page}")
        markdown = page.read_text(encoding="utf-8-sig")
        title = "usage" if owner else "use the package"
        items = list(scan_markdown(markdown))
        tool_only = owner in tools if owner else set(sources) == tools
        obsolete = any(re.search(r"\b(?:package is obsolete|obsolete package)\b", line.text, re.I)
                       for line in items if not isinstance(line, FencedBlock))
        if (tool_only or obsolete) and not any(isinstance(item, FencedBlock) and item.language == "csharp"
                                              and title in item.sections for item in items):
            continue
        yield from extract_samples(markdown, source_file=page.relative_to(root).as_posix(),
                                   is_root=owner is None, owner_package_id=owner)


def verify_assets(directory, cache, feed, feed_versions, refs):
    assets = product.read_json(directory / "obj/project.assets.json")
    rows = [{"id": name} for name in feed_versions]
    version = next(iter(feed_versions.values()))
    product.restored_candidates(assets, cache, feed, rows, version, refs[0][0])
    local = {name.casefold() for name in feed_versions}
    required = {name.casefold() for name, _ in refs}
    targets = assets.get("targets")
    if not isinstance(targets, dict) or not targets:
        raise ValueError("missing consumer dependency graph")
    for graph in targets.values():
        if not isinstance(graph, dict) or not all(isinstance(node, dict) for node in graph.values()):
            raise ValueError("invalid consumer dependency graph")
        for node in graph.values():
            required.update(dep.casefold() for dep in node.get("dependencies", {}) if dep.casefold() in local)
        if not graph.keys() <= assets["libraries"].keys():
            raise ValueError("dependency graph contains assets missing from libraries")
        resolved = {key.split("/")[0].casefold() for key in graph}
        if required - resolved:
            raise ValueError(f"missing restored local packages: {sorted(required - resolved)}")
    return sorted(assets["libraries"])


def require_sdk(directory: Path, env: dict[str, str], role: str) -> None:
    # SDK roll-forward can select a different major from the one in global.json.
    selected = product.run_command(["dotnet", "--version"], directory, env, capture=True, timeout=DOTNET_TIMEOUT)
    if not SDK_VERSION.fullmatch(selected.strip()):
        raise ValueError(f"README sample {role} requires the .NET 11 SDK")


def run_consumer_sample(sample, feed, feed_versions, tfm, sdk, *, upstream=UPSTREAM):
    refs = resolve_sample_references(sample, feed_versions)
    with tempfile.TemporaryDirectory(prefix="hexalith-consumer-") as temporary:
        root = Path(temporary).resolve()
        shutil.copyfile(sdk, root / "global.json")
        directory = root / "consumer"
        cache = root / "packages"
        project, config = write_consumer_project(directory, sample, tfm, refs, feed, cache, feed_versions, upstream)
        env = {key: value for key, value in os.environ.items()
               if not key.casefold().startswith(("restore", "nuget_", "directorybuild", "directorypackages"))}
        env.update(NUGET_PACKAGES=str(cache), NUGET_HTTP_CACHE_PATH=str(root / "http"),
                   NUGET_PLUGINS_CACHE_PATH=str(root / "plugins"), NUGET_SCRATCH=str(root / "scratch"),
                   DOTNET_CLI_HOME=str(root / "home"), DOTNET_NOLOGO="1", MSBUILDDISABLENODEREUSE="1",
                   DOTNET_CLI_DO_NOT_USE_MSBUILD_SERVER="1", DOTNET_GENERATE_ASPNET_CERTIFICATE="false")

        def dotnet(*arguments):
            return product.run_command(["dotnet", *arguments], directory, env, capture=True, timeout=DOTNET_TIMEOUT)

        require_sdk(directory, env, "consumer")
        flags = [*product.FEED_FLAGS, "-p:ManagePackageVersionsCentrally=false", "-p:UseSharedCompilation=false"]
        dotnet("restore", str(project), "--configfile", str(config), "--packages", str(cache), *flags)
        graph = verify_assets(directory, cache, feed, feed_versions, refs)
        dotnet("build", str(project), "--configuration", "Release", "--no-restore", *flags)
        stdout = dotnet("exec", str(directory / "bin" / "Release" / tfm / f"{project.stem}.dll"))
        diff = compare_stdout_lines(stdout, sample.expected_output)
        if diff:
            raise SampleError("D-QUICKSTART", f"sample stdout mismatch\n{diff}", file=sample.source_file, line=sample.line)
        print(json.dumps(dict(file=sample.source_file, line=sample.line, framework=tfm, assets=graph, stdout=stdout)))


def execute(prepared, tfm=None, *, upstream=UPSTREAM):
    try:
        sdk = prepared.root / "global.json"
        if tfm is not None and tfm != README_TFM:
            raise ValueError(f"README samples require {README_TFM}")
        if not SDK_VERSION.fullmatch(product.read_json(sdk)["sdk"]["version"]):
            raise ValueError("README samples require the .NET 11 SDK in global.json")
        require_sdk(prepared.root, dict(os.environ), "publisher")
        with tempfile.TemporaryDirectory(prefix="hexalith-readme-") as temporary:
            feed = Path(temporary).resolve() / "feed"
            version = f"0.0.0-sample.v{secrets.token_hex(12)}"
            sources, tools = pack(prepared, feed, version)
            feed_versions = dict.fromkeys(sources, version)
            for sample in samples(prepared.root, sources, tools):
                run_consumer_sample(sample, feed, feed_versions, README_TFM, sdk, upstream=upstream)
    except (OSError, ValueError, KeyError, TypeError, SampleError, ElementTree.ParseError, zipfile.BadZipFile) as error:
        raise PipelineError(f"README samples failed: {error}") from error
