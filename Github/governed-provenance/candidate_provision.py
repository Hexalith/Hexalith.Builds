"""Public verification inputs and the cold package cache for the Memories worker."""
import base64
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.request
import xml.etree.ElementTree as ET

BUILDS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BUILDS / "Tools/tool-qualification"))
import qualification as q

# Independently reviewed after acceptance. Neither the caller nor its checkout selects this path.
BRANCH = f"repos/{q.BUILDS}/branches/main"
PUBLIC = f"repos/{q.BUILDS}/contents/Tools/tool-qualification/"
ASPIRE = {"aspire.hosting.orchestration.linux-x64": "dcp",
          "aspire.dashboard.sdk.linux-x64": "Aspire.Dashboard"}


def read(path, token):
    request = urllib.request.Request("https://api.github.com/" + path,
                                     headers={"Cache-Control": "no-cache, no-store"})
    request.add_unredirected_header("Authorization", "Bearer " + token)
    with urllib.request.build_opener(q.NoRedirect).open(request, timeout=30) as response:
        q.require(response.status == 200)
        return q.parse(response.read(1048577))


def approved_files(token):
    # Resolve once so a branch update cannot mix policies and archives.
    branch = read(BRANCH, token)
    commit = branch["commit"]["sha"]
    q.require(branch["name"] == "main" and branch["protected"] is True and re.fullmatch("[0-9a-f]{40}", commit))
    names = ("memories.policy.json", *(kind + ".zip" for kind in q.KINDS))
    return {name: q.contents(read(f"{PUBLIC}{name}?ref={commit}", token)) for name in names}


def recheck(token):
    for name, raw in approved_files(token).items():
        installed = "policy.json" if name == "memories.policy.json" else name
        q.require(raw == (q.ROOT / installed).read_bytes())


def stage(directory, entry, revision, token):
    """Authenticate all three publications before exposing any files to the worker."""
    def get(path):
        return read(path, token)

    files = approved_files(token)
    policy = q.parse(files["memories.policy.json"])
    q.require(set(policy) == {"schema", "scope", "issuers", "candidate"}
              and set(policy["issuers"]) == set(q.KINDS))
    q.validate_policy(policy, q.KINDS)
    release = policy["scope"]["release"]
    reviewed = policy["candidate"]
    q.require(entry["ModuleId"] == "memories" and reviewed["repository"] == entry["Repository"]
              == "Hexalith/Hexalith.Memories" and reviewed["committedRevision"] == revision
              and release["version"] == entry["ToolVersion"] and release["buildsCommit"] == entry["WorkflowSha"])
    active = q.current(get)
    q.require(set(active) == set(q.KINDS)
              and reviewed["platformAcceptance"] == active["platformAcceptance"]["recordDigest"])
    directory.mkdir(mode=0o700)
    previous = {}
    for kind in q.KINDS:
        name = kind + ".zip"
        (directory / name).write_bytes(files[name])
        previous[kind] = q.prerequisite(directory, policy, kind, previous, active, get)
    q.require(q.current(get) == active and approved_files(token) == files)
    (directory / "policy.json").write_bytes(files["memories.policy.json"])


def restore(directory, entry):
    """Download only the enrolled released archives and the two Linux Aspire tools."""
    pins = entry["Suite"]["ReleasedArchives"]
    artifacts = [row for row in entry["Artifacts"] if row["Catalog"] is not None]
    versions = {row["Id"]: row["Version"] for row in artifacts}
    q.require(len(artifacts) == len(versions) == 14 and versions.keys() == pins.keys())
    aspire = ET.parse(BUILDS / "Props/Directory.Packages.props").findtext(".//HexalithAspireAppHostSdkVersion")
    project = ET.Element("Project", Sdk="Microsoft.NET.Sdk")
    ET.SubElement(ET.SubElement(project, "PropertyGroup"), "TargetFramework").text = "net11.0"
    group = ET.SubElement(project, "ItemGroup")
    for name, version in (versions | dict.fromkeys(ASPIRE, aspire)).items():
        q.require(re.fullmatch(r"[a-zA-Z0-9_.-]+", name) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version))
        ET.SubElement(group, "PackageDownload", Include=name, Version=f"[{version}]")
    directory.mkdir(mode=0o700)
    ET.ElementTree(project).write(directory / "prerequisites.csproj")
    cache = directory / "packages"
    subprocess.run(["dotnet", "restore", "prerequisites.csproj", "-noAutoResponse", "--packages", str(cache),
                    "--configfile", str(BUILDS / "NuGet.ci.Config"), "-p:NuGetAudit=true", "-p:NuGetAuditMode=all"],
                   cwd=directory, check=True, timeout=300)
    for name, version in versions.items():
        key = name.lower()
        with (cache / key / version / f"{key}.{version}.nupkg").open("rb") as stream:
            q.require(hashlib.file_digest(stream, "sha512").digest() == base64.b64decode(pins[name], validate=True))
    for name, binary in ASPIRE.items():
        path = cache / name / aspire / "tools" / binary
        q.require(path.is_file() and os.access(path, os.X_OK))
