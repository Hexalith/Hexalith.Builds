#!/usr/bin/env python3
"""Validate already-built packages and isolated consumers without rebuilding a module.

Product IDs, archive assertions and consumer sources belong to the module.
This runner owns packing, temporary feeds, restore isolation and execution.
The interface is fail closed and deliberately supports one explicit framework.
"""

from __future__ import annotations

import argparse
from copy import deepcopy
import ctypes
from datetime import UTC, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile


NUGET_CONFIG = Path(__file__).resolve().parents[2] / "NuGet.ci.Config"
IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\Z")
VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-[0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*)?\Z")
FRAMEWORK = re.compile(r"net[0-9]+\.[0-9]+\Z")
PROPERTIES = ("PackageId", "PackageVersion", "IsPackable", "TargetFramework", "TargetFrameworks", "TargetPath", "AssemblyName")
FLAGS = ("-noAutoResponse", "-p:Configuration=Release", "-p:UseHexalithProjectReferences=false",
         "-p:ShouldUnsetParentConfigurationAndPlatform=false", "-p:UseSharedCompilation=false", "-warnaserror")
FEED_FLAGS = ("-p:ImportDirectoryBuildProps=false", "-p:ImportDirectoryBuildTargets=false",
              "-p:RestoreAdditionalProjectSources=", "-p:RestoreFallbackFolders=",
              "-p:RestoreAdditionalProjectFallbackFolders=",
              "-p:DisableImplicitNuGetFallbackFolder=true", "-p:RestoreIgnoreFailedSources=false",
              "-p:CustomBeforeMicrosoftCommonProps=", "-p:CustomAfterMicrosoftCommonProps=",
              "-p:CustomBeforeMicrosoftCommonTargets=", "-p:CustomAfterMicrosoftCommonTargets=",
              "-p:NuGetAuditLevel=low")
ASSEMBLY_PROOF = "candidate-assembly.sha256"
JOB_AUTHOR = "hexalith-private-validation-job"
SIGNATURE = ".signature.p7s"
TIMESTAMPER = "http://timestamp.digicert.com"
COMMAND_TIMEOUT_SECONDS = 300


class ValidationError(ValueError):
    """A package contract or product command failed."""


def unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def read_json(path: Path) -> dict:
    result = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    if not isinstance(result, dict):
        raise ValidationError(f"expected JSON object: {path}")
    return result


def source_path(root: Path, value: object, suffix: str) -> Path:
    """Reject computed, escaping and symlinked module inputs."""
    if (not isinstance(value, str) or not value.endswith(suffix) or "\\" in value
            or any(ord(char) < 32 for char in value) or re.match(r"[A-Za-z]:", value)
            or any(part in ("", ".", "..") for part in value.split("/"))):
        raise ValidationError(f"invalid module source path: {value!r}")
    path = root / value
    if not path.resolve().is_relative_to(root) or any(item.is_symlink() for item in (path, *path.parents)):
        raise ValidationError(f"module source escapes or traverses a symlink: {value!r}")
    if not path.is_file():
        raise ValidationError(f"missing module source: {value}")
    return path


def load_contract(root: Path, relative: str) -> tuple[dict, list[dict]]:
    contract = read_json(source_path(root, relative, ".json"))
    if (set(contract) != {"schema", "manifest", "archiveValidator", "targetFramework", "consumers"}
            or contract["schema"] != "hexalith.product-validation.v1"
            or not isinstance(contract["targetFramework"], str)
            or not FRAMEWORK.fullmatch(contract["targetFramework"])):
        raise ValidationError("invalid product-validation contract")
    source_path(root, contract["archiveValidator"], ".py")
    manifest = read_json(source_path(root, contract["manifest"], ".json"))
    if set(manifest) != {"packages"}:
        raise ValidationError("manifest must contain a nonempty packages array")
    rows = package_rows(root, manifest)
    consumers = contract["consumers"]
    if (not isinstance(consumers, dict) or set(consumers) != {row["id"] for row in rows}):
        raise ValidationError("consumers must cover exactly the package manifest")
    for relative in consumers.values():
        source_path(root, relative, ".cs")
    source_path(root, "global.json", ".json")
    return contract, rows


def package_rows(root: Path, manifest: dict) -> list[dict]:
    rows = manifest.get("packages")
    if not isinstance(rows, list) or not rows:
        raise ValidationError("manifest must contain a nonempty packages array")
    ids, projects = set(), set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"id", "project"}:
            raise ValidationError("each package needs only id and project")
        identity = row["id"]
        if (not isinstance(identity, str) or not IDENTIFIER.fullmatch(identity)
                or identity.casefold() in ids or row["project"] in projects):
            raise ValidationError("invalid or duplicate package identity/project")
        source_path(root, row["project"], ".csproj")
        ids.add(identity.casefold())
        projects.add(row["project"])
    return rows


def load_existing_feed_contract(root: Path, relative: str) -> tuple[dict, list[dict]]:
    contract = read_json(source_path(root, relative, ".json"))
    if (set(contract) != {"schema", "manifest", "archiveValidator", "targetFramework", "consumers", "archiveOnly"}
            or contract["schema"] != "hexalith.product-validation.existing-feed.v1"
            or not isinstance(contract["targetFramework"], str)
            or not FRAMEWORK.fullmatch(contract["targetFramework"])):
        raise ValidationError("invalid existing-feed product-validation contract")
    source_path(root, contract["archiveValidator"], ".py")
    source_path(root, "global.json", ".json")
    rows = package_rows(root, read_json(source_path(root, contract["manifest"], ".json")))
    archive_only = contract["archiveOnly"]
    consumers = contract["consumers"]
    if (not isinstance(archive_only, dict) or any(
            not isinstance(command, str) or not IDENTIFIER.fullmatch(command) for command in archive_only.values())
            or not isinstance(consumers, dict) or not consumers
            or set(consumers) & set(archive_only)
            or set(consumers) | set(archive_only) != {row["id"] for row in rows}):
        raise ValidationError("consumers and archive-only tools must partition the package manifest")
    for consumer in consumers.values():
        if (not isinstance(consumer, dict) or set(consumer) != {"source", "assembly"}
                or not isinstance(consumer["assembly"], str) or not IDENTIFIER.fullmatch(consumer["assembly"])):
            raise ValidationError("each existing-feed consumer needs a source and assembly name")
        source_path(root, consumer["source"], ".cs")
    return contract, rows


def stop_command_tree(process: subprocess.Popen) -> None:
    """Stop the private process group and reap adopted forwarded children."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        process.wait()
        return
    deadline = time.monotonic() + 0.5
    while True:
        if process.poll() is not None:
            while True:
                try:
                    child, _status = os.waitpid(-process.pid, os.WNOHANG)
                except ChildProcessError:
                    break
                if child == 0:
                    break
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            process.wait()
            return
        if time.monotonic() >= deadline:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(0.01)


def run_command(arguments: list[str], root: Path, environment: dict[str, str], *,
                capture: bool = False, timeout: float | None = None) -> str:
    """Use argv and contain/reap the command's process tree before returning."""
    # Linux subreaping lets us wait for forwarded grandchildren after their
    # immediate parent exits; process-group signals alone leave orphan zombies.
    libc = ctypes.CDLL(None, use_errno=True)
    previous = ctypes.c_int()
    if (libc.prctl(37, ctypes.byref(previous), 0, 0, 0) != 0
            or libc.prctl(36, 1, 0, 0, 0) != 0):
        raise OSError(ctypes.get_errno(), "cannot contain the command's forwarded children")
    process = None
    stdout, stderr = "", ""
    timeout_error: subprocess.TimeoutExpired | None = None
    try:
        process = subprocess.Popen(arguments, cwd=root, env=environment, text=True, start_new_session=True,
                                   stdout=subprocess.PIPE if capture else None,
                                   stderr=subprocess.PIPE if capture else None)
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            timeout_error = error
    finally:
        # A second cancellation must not interrupt tree cleanup or restore the
        # subreaper state before all owned descendants have been observed gone.
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT, signal.SIGHUP})
        try:
            if process is not None:
                stop_command_tree(process)
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        stream.close()
        finally:
            restored = libc.prctl(36, previous.value, 0, 0, 0)
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
            if restored != 0:
                raise OSError(ctypes.get_errno(), "cannot restore command containment state")
    label = " ".join(arguments[:3 if arguments[:2] == ["dotnet", "nuget"] else 2])
    if timeout_error is not None:
        if capture:
            for chunk in (timeout_error.stdout, timeout_error.stderr):
                if chunk:
                    text = chunk.decode("utf-8", errors="replace") if isinstance(chunk, bytes) else chunk
                    print(text, end="", file=sys.stderr)
        raise ValidationError(f"{label} timed out after {timeout}s") from timeout_error
    if process.returncode:
        if capture:
            print(stdout, end="", file=sys.stderr)
            print(stderr, end="", file=sys.stderr)
        raise ValidationError(f"{label} failed ({process.returncode})")
    return stdout if capture else ""


def evaluated_package(root: Path, row: dict, framework: str, environment: dict[str, str]) -> dict:
    """Run version targets only; require the Release output from the existing build."""
    output = run_command(["dotnet", "msbuild", row["project"], "-target:GetAssemblyVersion",
                          "-getProperty:" + ",".join(PROPERTIES), *FLAGS], root, environment, capture=True)
    values = json.loads(output).get("Properties", {})
    if (set(values) != set(PROPERTIES) or any(not isinstance(value, str) for value in values.values())
            or values["PackageId"] != row["id"] or values["IsPackable"].casefold() != "true"
            or values["TargetFramework"] != framework or values["TargetFrameworks"]
            or not VERSION.fullmatch(values["PackageVersion"])
            or not IDENTIFIER.fullmatch(values["AssemblyName"])):
        raise ValidationError(f"invalid evaluated Release package: {row['id']}")
    target = Path(values["TargetPath"])
    if not target.is_absolute():
        target = root / target
    target = target.resolve()
    if (not target.is_relative_to(root) or not target.is_file()
            or not target.with_suffix(".pdb").is_file()):
        raise ValidationError(f"existing Release assembly/symbol output is missing: {row['id']}")
    values["TargetPath"] = str(target)
    return values


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fingerprints(directory: Path) -> dict[str, str]:
    if directory.is_symlink():
        raise ValidationError("candidate feed must not be a symlink")
    result = {}
    for path in directory.iterdir():
        if path.is_symlink() or not path.is_file():
            raise ValidationError("candidate feed contains a nonregular or symlink entry")
        result[path.name] = digest(path)
    return result


def require_unchanged(feed: Path, expected: dict[str, str], outputs: dict[Path, str]) -> None:
    if fingerprints(feed) != expected:
        raise ValidationError("candidate feed changed during validation")
    if any(digest(path) != original for path, original in outputs.items()):
        raise ValidationError("existing Release assembly/symbol outputs changed during validation")


def candidate_names(rows: list[dict], version: str, suffixes: tuple[str, ...]) -> set[str]:
    return {f"{row['id']}.{version}.{suffix}" for row in rows for suffix in suffixes}


def validate_tool(archive: zipfile.ZipFile, framework: str, command: str) -> None:
    settings = [name for name in archive.namelist()
                if re.fullmatch(rf"tools/{re.escape(framework)}/[A-Za-z0-9_.-]+/DotnetToolSettings\.xml", name)]
    if not settings:
        raise ValidationError(f"DotnetTool settings missing for {command}")
    for path in settings:
        document = ET.fromstring(archive.read(path))
        commands = document.findall("./Commands/Command")
        if (document.tag != "DotNetCliTool" or document.get("Version") != "1" or len(commands) != 1
                or commands[0].get("Name") != command or commands[0].get("Runner") != "dotnet"):
            raise ValidationError(f"invalid DotnetTool settings for {command}")
        entry = commands[0].get("EntryPoint", "")
        if (not entry.endswith(".dll") or not IDENTIFIER.fullmatch(entry)
                or (payload := path.rsplit("/", 1)[0] + "/" + entry) not in archive.namelist()
                or not archive.getinfo(payload).file_size):
            raise ValidationError(f"DotnetTool entry point missing for {command}")


def archive_inventory(feed: Path, rows: list[dict], version: str, *,
                      archive_only: dict[str, str] | None = None, framework: str = "") -> None:
    """The product validator handles payload/dependency boundaries after this check."""
    suffixes = ("nupkg", "snupkg") if archive_only is None else ("nupkg",)
    expected = candidate_names(rows, version, suffixes)
    if {path.name for path in feed.iterdir()} != expected:
        if archive_only is None:
            raise ValidationError("package/symbol output differs from the manifest and built version")
        raise ValidationError("existing feed differs from the manifest and expected version")
    for path in sorted(feed.iterdir()):
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if (len(names) != len(set(names)) or any(
                    name.startswith("/") or "\\" in name or ".." in name.split("/") for name in names)):
                raise ValidationError(f"unsafe package ZIP: {path.name}")
            specs = [name for name in names if name.endswith(".nuspec")]
            if len(specs) != 1:
                raise ValidationError(f"expected one nuspec: {path.name}")
            document = ET.fromstring(archive.read(specs[0]))
            for element in document.iter():
                element.tag = element.tag.rsplit("}", 1)[-1]
            metadata = document.findall("metadata")
            if document.tag != "package" or len(metadata) != 1:
                raise ValidationError(f"invalid package metadata: {path.name}")
            identity = metadata[0].findall("id")
            versions = metadata[0].findall("version")
            if (len(identity) != 1 or len(versions) != 1 or versions[0].text != version
                    or path.name != f"{identity[0].text}.{version}{path.suffix}"):
                raise ValidationError(f"package identity/version mismatch: {path.name}")
            if archive_only is not None:
                kinds = [entry.get("name", "").casefold()
                         for entry in metadata[0].findall("./packageTypes/packageType")]
                is_tool = kinds == ["dotnettool"]
                if (identity[0].text in archive_only) != is_tool or ("dotnettool" in kinds and not is_tool):
                    raise ValidationError(f"archive-only entries must be exactly the DotnetTool packages: {path.name}")
                if is_tool:
                    validate_tool(archive, framework, archive_only[identity[0].text])
    write_ledger(feed)


def write_ledger(feed: Path) -> None:
    (feed / "release-artifacts.sha256").write_text(
        "".join(f"{digest(path)}  {path.name}\n" for path in sorted(feed.iterdir())
                if path.suffix in (".nupkg", ".snupkg")), encoding="utf-8")


def job_signer(scratch: Path, environment: dict[str, str]) -> tuple[Path, str]:
    """Create a one-day code-signing identity, contained by the private job lifetime.

    The PFX has an empty password: confidentiality comes from the private scratch
    directory and owner-only files, with no secret in argv, environment or logs.
    Nothing is imported into an OS certificate store or used for publication.
    """
    directory = scratch / "signer"
    directory.mkdir(mode=0o700)
    key, certificate, der, pfx = (directory / name for name in ("key.pem", "certificate.pem", "certificate.der", "signer.pfx"))
    request = directory / "request.pem"
    config = directory / "openssl.cnf"
    (directory / "index.txt").touch(mode=0o600)
    config.write_text(
        "[ca]\ndefault_ca = signer\n"
        "[signer]\ndatabase = signer/index.txt\nnew_certs_dir = signer\nserial = signer/serial\n"
        "default_md = sha256\npolicy = subject\nx509_extensions = code_signing\n"
        "[subject]\ncommonName = supplied\n"
        "[code_signing]\nbasicConstraints = critical,CA:FALSE\n"
        "keyUsage = critical,digitalSignature\nextendedKeyUsage = codeSigning\n",
        encoding="utf-8",
    )
    # Pre-create owner-only outputs, including the PFX, before tools write them.
    for path in (key, certificate, der, pfx):
        path.touch(mode=0o600)
    run_command(["openssl", "req", "-new", "-newkey", "rsa:3072", "-noenc", "-sha256",
                 "-subj", "/CN=Hexalith private candidate validation", "-keyout", str(key), "-out", str(request)],
                scratch, environment, capture=True)
    now = datetime.now(UTC)
    # NuGet checks the whole RFC 3161 accuracy interval, which can start before
    # the runner's signing time. Allow bounded clock skew without moving expiry.
    start = (now - timedelta(minutes=5)).strftime("%Y%m%d%H%M%SZ")
    end = (now + timedelta(days=1)).strftime("%Y%m%d%H%M%SZ")
    run_command(["openssl", "ca", "-selfsign", "-batch", "-notext", "-rand_serial", "-config", str(config),
                 "-keyfile", str(key), "-in", str(request), "-out", str(certificate), "-startdate", start, "-enddate", end],
                scratch, environment, capture=True)
    run_command(["openssl", "pkcs12", "-export", "-inkey", str(key), "-in", str(certificate),
                 "-out", str(pfx), "-passout", "pass:"], scratch, environment, capture=True)
    run_command(["openssl", "x509", "-in", str(certificate), "-outform", "DER", "-out", str(der)],
                scratch, environment, capture=True)
    return pfx, digest(der).upper()


def package_payload(path: Path) -> dict[str, str]:
    """Snapshot every uncompressed entry, rejecting ambiguous signed inventories."""
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise ValidationError(f"duplicate package ZIP entries: {path.name}")
        return {name: hashlib.sha256(archive.read(name)).hexdigest() for name in names}


def sign_candidates(feed: Path, rows: list[dict], version: str, pfx: Path, fingerprint: str,
                    config: Path, environment: dict[str, str]) -> None:
    """Sign exactly the validated regular archives, authenticating before admission."""
    frozen = fingerprints(feed)
    for row in rows:
        path = feed / f"{row['id']}.{version}.nupkg"
        payload = package_payload(path)
        if SIGNATURE in payload:
            raise ValidationError(f"candidate is already signed before job authentication: {path.name}")
        run_command(["dotnet", "nuget", "sign", str(path), "--certificate-path", str(pfx),
                     "--hash-algorithm", "SHA256", "--allow-untrusted-root", "--timestamper", TIMESTAMPER,
                     "--timestamp-hash-algorithm", "SHA256", "--verbosity", "minimal"],
                    feed.parent, environment, capture=True, timeout=COMMAND_TIMEOUT_SECONDS)
        authenticate_candidate(path, pfx.with_name("certificate.pem"), fingerprint, config, environment)
        signed = package_payload(path)
        if (set(signed) != set(payload) | {SIGNATURE}
                or any(signed.get(name) != original for name, original in payload.items())):
            raise ValidationError(f"signing changed candidate ZIP payload: {path.name}")
        frozen[path.name] = digest(path)
        if fingerprints(feed) != frozen:
            raise ValidationError("signing changed unselected feed bytes")
    write_ledger(feed)


def authenticate_candidate(path: Path, certificate: Path, fingerprint: str, config: Path,
                           environment: dict[str, str]) -> None:
    # A trusted timestamp can outlive the job certificate. Check both the
    # certificate at the current time and the package at its signing timestamp.
    run_command(["openssl", "verify", "-trusted", str(certificate), "-check_ss_sig", str(certificate)],
                path.parent.parent, environment, capture=True, timeout=COMMAND_TIMEOUT_SECONDS)
    verification = run_command(
        ["dotnet", "nuget", "verify", str(path), "--all", "--certificate-fingerprint", fingerprint,
         "--configfile", str(config), "--verbosity", "minimal"],
        path.parent.parent, environment, capture=True, timeout=COMMAND_TIMEOUT_SECONDS,
    )
    # NuGet can report invalid timestamp bounds as a warning for the job author.
    if re.search(r"\bNU3037\b", verification):
        raise ValidationError(f"{path.name}: NU3037: author signature timestamp is outside certificate validity")


def consumer_config(destination: Path, feed: Path, rows: list[dict], base: Path, fingerprint: str, *,
                    exclusive: bool = False) -> None:
    """Preserve public policy, adding exact candidate mappings and one job author."""
    document = ET.parse(base)
    root = document.getroot()
    sources = root.find("packageSources")
    mappings = root.find("packageSourceMapping")
    signers = root.find("trustedSigners")
    if (sources is None or mappings is None or any(node.get("key") == "candidate" for node in sources)
            or signers is None or any(node.get("name") == JOB_AUTHOR for node in signers)
            or re.fullmatch(r"[A-F0-9]{64}", fingerprint) is None
            or root.find("./config/add[@key='signatureValidationMode'][@value='require']") is None):
        raise ValidationError("shared strict NuGet signature/source configuration is required")
    if exclusive:
        known = {row["id"].casefold() for row in rows}
        if any(node.get("pattern", "").casefold() in known for node in mappings.findall("./packageSource/package")):
            raise ValidationError("a public source also maps an exact candidate package ID")
    ET.SubElement(sources, "add", key="candidate", value=str(feed))
    candidate = ET.SubElement(mappings, "packageSource", key="candidate")
    for row in rows:
        ET.SubElement(candidate, "package", pattern=row["id"])
    author = ET.SubElement(signers, "author", name=JOB_AUTHOR)
    ET.SubElement(author, "certificate", fingerprint=fingerprint, hashAlgorithm="SHA256", allowUntrustedRoot="true")
    document.write(destination, encoding="utf-8", xml_declaration=True)


def restored_candidates(assets: dict, cache: Path, feed: Path, rows: list[dict], version: str, identity: str) -> None:
    """Require candidate versions, exact archive bytes, and the isolated feed source."""
    libraries = assets.get("libraries")
    if (not isinstance(libraries, dict) or identity + "/" + version not in libraries
            or any(not isinstance(value, dict) or value.get("type") != "package" for value in libraries.values())):
        raise ValidationError(f"consumer did not restore only packages including its exact candidate: {identity}")
    known = {row["id"].casefold(): row["id"] for row in rows}
    for key in libraries:
        package, restored_version = key.split("/", 1)
        if package.casefold() not in known:
            continue
        if restored_version != version:
            raise ValidationError(f"wrong restored candidate version: {key}")
        directory = cache / package.lower() / version.lower()
        restored = directory / f"{package.lower()}.{version.lower()}.nupkg"
        original = feed / f"{known[package.casefold()]}.{version}.nupkg"
        if digest(restored) != digest(original):
            raise ValidationError(f"restored candidate bytes differ: {key}")
        if read_json(directory / ".nupkg.metadata").get("source") != str(feed):
            raise ValidationError(f"restored candidate is not from the isolated feed: {key}")


def direct_runtime_digest(assets: dict, archive_path: Path, identity: str, version: str,
                          framework: str, assembly: str) -> str:
    """Bind the smoke test to the compile/runtime assets NuGet selected for its direct candidate."""
    candidate = assets.get("targets", {}).get(framework, {}).get(f"{identity}/{version}", {})
    with zipfile.ZipFile(archive_path) as archive:
        for kind in ("compile", "runtime"):
            selected = [path for path in candidate.get(kind, {}) if path.rsplit("/", 1)[-1] == f"{assembly}.dll"]
            if (len(selected) != 1 or selected[0] not in archive.namelist()
                    or not archive.getinfo(selected[0]).file_size):
                raise ValidationError(f"direct candidate did not supply the selected {kind} assembly: {identity}")
        return hashlib.sha256(archive.read(selected[0])).hexdigest()


def existing_feed_flags(cache: Path) -> tuple[str, ...]:
    return (*FEED_FLAGS, f"-p:RestorePackagesPath={cache}")


def consumer_project(root: Path, source: str, identity: str, assembly: str, framework: str, version: str, *,
                     prove_assembly: bool = False) -> None:
    project = ET.Element("Project", Sdk="Microsoft.NET.Sdk")
    properties = ET.SubElement(project, "PropertyGroup")
    for name, value in {"OutputType": "Exe", "TargetFramework": framework, "ImplicitUsings": "enable",
                        "Nullable": "enable", "TreatWarningsAsErrors": "true", "NuGetAudit": "true",
                        "NuGetAuditMode": "all", "ManagePackageVersionsCentrally": "true"}.items():
        ET.SubElement(properties, name).text = value
    ET.SubElement(ET.SubElement(project, "ItemGroup"), "PackageReference", Include=identity)
    ET.ElementTree(project).write(root / "Consumer.csproj", encoding="utf-8")
    packages = ET.Element("Project")
    ET.SubElement(ET.SubElement(packages, "ItemGroup"), "PackageVersion", Include=identity, Version=f"[{version}]")
    ET.ElementTree(packages).write(root / "Directory.Packages.props", encoding="utf-8")
    proof = f'''
var __hexalithProductAssembly = System.Reflection.Assembly.Load(new System.Reflection.AssemblyName("{assembly}"));
var __hexalithProductVersion = System.Reflection.CustomAttributeExtensions.GetCustomAttribute<System.Reflection.AssemblyInformationalVersionAttribute>(__hexalithProductAssembly)?.InformationalVersion;
if (__hexalithProductVersion?.Split('+')[0] != "{version}")
    throw new System.InvalidOperationException($"Wrong compiled package informational version: {{__hexalithProductVersion}}");
'''
    if prove_assembly:
        proof += f'''
System.IO.File.WriteAllText("{ASSEMBLY_PROOF}", System.Convert.ToHexString(
    System.Security.Cryptography.SHA256.HashData(System.IO.File.ReadAllBytes(__hexalithProductAssembly.Location))));
'''
    (root / "Program.cs").write_text(source + proof, encoding="utf-8")


def copy_existing_feed(source: Path, feed: Path, rows: list[dict], version: str) -> dict[str, str]:
    if any(path.is_symlink() for path in (source, *source.parents)):
        raise ValidationError("existing feed must not traverse symlinks")
    if {path.name for path in source.iterdir()} != candidate_names(rows, version, ("nupkg",)):
        raise ValidationError("existing feed differs from the manifest and expected version")
    original = fingerprints(source)
    for name in original:
        shutil.copyfile(source / name, feed / name)
    if fingerprints(feed) != original:
        raise ValidationError("existing feed changed while creating the private copy")
    require_unchanged(source, original, {})
    return original


def run(root: Path, contract_path: str, *, nuget_config: Path = NUGET_CONFIG,
        existing_feed: Path | None = None, expected_version: str | None = None) -> None:
    if sys.platform != "linux":
        raise ValidationError("candidate signing is qualified on Linux only; refusing before packing")
    root = root.resolve()
    if existing_feed is None:
        if expected_version is not None:
            raise ValidationError("an expected version requires an existing feed")
        contract, rows = load_contract(root, contract_path)
    else:
        if expected_version is None or not VERSION.fullmatch(expected_version):
            raise ValidationError("existing feed requires a valid expected package version")
        if ".." in existing_feed.parts:
            raise ValidationError("existing feed must not contain parent traversal")
        existing_feed = Path(os.path.abspath(existing_feed))
        contract, rows = load_existing_feed_contract(root, contract_path)
    framework = contract["targetFramework"]
    environment = os.environ.copy()
    for key in list(environment):
        if key.casefold().startswith("hexalith") or key.casefold() in {
                "usehexalithprojectreferences", "usenugetdeps", "msbuildsdkspath", "msbuildextensionspath",
                "directorybuildpropspath", "directorybuildtargetspath", "directorypackagespropspath"}:
            environment.pop(key)
        elif existing_feed is not None and key.casefold() in {
                "restoresources", "nuget_credentialproviders_path", "nuget_plugin_paths"}:
            environment.pop(key)
    environment.update(DOTNET_CLI_DO_NOT_USE_MSBUILD_SERVER="1", MSBUILDDISABLENODEREUSE="1",
                       DOTNET_GENERATE_ASPNET_CERTIFICATE="false")
    if existing_feed is None:
        evaluated = [evaluated_package(root, row, framework, environment) for row in rows]
        versions = {values["PackageVersion"] for values in evaluated}
        if len(versions) != 1:
            raise ValidationError("built package versions differ")
        version = versions.pop()
        outputs = {path: digest(path) for values in evaluated
                   for path in (Path(values["TargetPath"]), Path(values["TargetPath"]).with_suffix(".pdb"))}
        consumers = [(row["id"], values["AssemblyName"], contract["consumers"][row["id"]])
                     for row, values in zip(rows, evaluated, strict=True)]
        archive_only = None
    else:
        version = expected_version
        outputs = {}
        consumers = [(identity, consumer["assembly"], consumer["source"])
                     for identity, consumer in contract["consumers"].items()]
        archive_only = contract["archiveOnly"]

    with tempfile.TemporaryDirectory(prefix="hexalith-product-validation-") as temporary:
        scratch = Path(temporary)
        if scratch.resolve().is_relative_to(root):
            raise ValidationError("consumer scratch must be outside the module repository")
        (scratch / "global.json").write_bytes((root / "global.json").read_bytes())
        feed = scratch / "feed"
        feed.mkdir()
        if existing_feed is None:
            for row in rows:
                run_command(["dotnet", "pack", row["project"], "--no-build", "--no-restore", "--output", str(feed),
                             "--include-symbols", "-p:SymbolPackageFormat=snupkg", f"-p:Version={version}",
                             f"-p:PackageVersion={version}", f"-p:MinVerVersionOverride={version}", *FLAGS], root, environment)
            if any(digest(path) != original for path, original in outputs.items()):
                raise ValidationError("packing changed the existing Release assembly/symbol outputs")
        else:
            source_bytes = copy_existing_feed(existing_feed, feed, rows, version)
        archive_inventory(feed, rows, version, archive_only=archive_only, framework=framework)
        frozen = fingerprints(feed)
        run_command([sys.executable, str(source_path(root, contract["archiveValidator"], ".py")), str(feed)], root, environment)
        require_unchanged(feed, frozen, outputs)
        signing_temp = scratch / "signing-temp"
        signing_temp.mkdir(mode=0o700)
        signing = dict(environment, DOTNET_CLI_HOME=str(scratch / "signing-cli-home"),
                       TMPDIR=str(signing_temp), TMP=str(signing_temp), TEMP=str(signing_temp))
        pfx, fingerprint = job_signer(scratch, signing)
        try:
            config = scratch / "NuGet.Config"
            consumer_config(config, feed, rows, nuget_config, fingerprint, exclusive=existing_feed is not None)
            sign_candidates(feed, rows, version, pfx, fingerprint, config, signing)
        finally:
            shutil.rmtree(pfx.parent)
        frozen = fingerprints(feed)
        require_unchanged(feed, frozen, outputs)
        for number, (identity, assembly, source) in enumerate(consumers):
            consumer = scratch / ("consumer-" + str(number))
            consumer.mkdir()
            (consumer / "global.json").write_bytes((root / "global.json").read_bytes())
            consumer_project(consumer, source_path(root, source, ".cs").read_text(encoding="utf-8"),
                             identity, assembly, framework, version, prove_assembly=existing_feed is not None)
            config = consumer / "NuGet.Config"
            consumer_config(config, feed, rows, nuget_config, fingerprint, exclusive=existing_feed is not None)
            private = deepcopy(environment)
            private.update(NUGET_PACKAGES=str(consumer / "packages"), NUGET_HTTP_CACHE_PATH=str(consumer / "http-cache"),
                           NUGET_PLUGINS_CACHE_PATH=str(consumer / "plugins-cache"), DOTNET_CLI_HOME=str(consumer / "cli-home"))
            cache = Path(private["NUGET_PACKAGES"])
            isolated = existing_feed_flags(cache) if existing_feed is not None else ()
            run_command(["dotnet", "restore", "Consumer.csproj", "--configfile", str(config), *FLAGS,
                         *isolated, "-p:NuGetAudit=true", "-p:NuGetAuditMode=all"], consumer, private)
            require_unchanged(feed, frozen, outputs)
            assets = read_json(consumer / "obj/project.assets.json")
            restored_candidates(assets, cache, feed, rows, version, identity)
            if existing_feed is not None:
                assembly_digest = direct_runtime_digest(
                    assets, feed / f"{identity}.{version}.nupkg", identity, version, framework, assembly)
            run_command(["dotnet", "build", "Consumer.csproj", "--no-restore", *FLAGS,
                         *isolated, "-p:NuGetAudit=true", "-p:NuGetAuditMode=all"], consumer, private)
            require_unchanged(feed, frozen, outputs)
            run_command(["dotnet", str(consumer / "bin/Release" / framework / "Consumer.dll")], consumer, private)
            if existing_feed is not None:
                proof = consumer / ASSEMBLY_PROOF
                if not proof.is_file() or proof.is_symlink():
                    raise ValidationError(f"consumer did not complete the assembly proof: {identity}")
                if proof.read_text(encoding="utf-8").casefold() != assembly_digest:
                    raise ValidationError(f"loaded assembly bytes differ from the direct candidate: {identity}")
            require_unchanged(feed, frozen, outputs)
            print(f"{identity} {version}: isolated consumer passed", flush=True)
        if existing_feed is not None:
            require_unchanged(existing_feed, source_bytes, {})
            for row in rows:
                if row["id"] in archive_only:
                    print(f"{row['id']} {version}: authenticated archive-only tool passed", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=os.environ.get("GITHUB_WORKSPACE", "."))
    parser.add_argument("--contract", required=True)
    parser.add_argument("--existing-feed", type=Path, help="directory of unsigned prepacked .nupkg files")
    parser.add_argument("--version", help="expected version of all archives in --existing-feed")
    arguments = parser.parse_args()
    # Unwind TemporaryDirectory on ordinary termination as well as exceptions
    # and Ctrl-C; run_command stops and observes the complete command group.
    def terminate(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, terminate)
    try:
        run(arguments.workspace, arguments.contract, existing_feed=arguments.existing_feed,
            expected_version=arguments.version)
        return 0
    except (ValueError, OSError, KeyError, TypeError, ET.ParseError, zipfile.BadZipFile) as error:
        print(f"Product validation failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    raise SystemExit(main())
