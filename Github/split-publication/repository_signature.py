"""Verify exactly one NuGet.org-signed package with the provisioned SDK."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import io
import zipfile
import lzma
import zlib

from canonical import ContractError, expect_version, sha256_bytes
from descriptor import _parse_nuspec_identity
from publication import NUGET_INDEX

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from package_archive import bounded_process, members, private_environment

SDK = "11.0.101"
TRUST_CONFIG = Path(__file__).resolve().parents[2] / "NuGet.ci.Config"
SIGNATURE = ".signature.p7s"
_PACKAGE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")
_FINGERPRINT = re.compile(r"[0-9A-F]{64}\Z")
_REPOSITORY_CERTIFICATE = {
    "Verifying the repository primary signature with certificate:",
    "Verifying the repository countersignature with certificate:",
}


def package_id(value: object) -> str:
    if not isinstance(value, str) or not _PACKAGE_ID.fullmatch(value):
        raise ContractError("invalid package identity")
    return value


def _fingerprints() -> frozenset[str]:
    signers = ET.parse(TRUST_CONFIG).getroot().findall("./trustedSigners/repository")
    if len(signers) != 1 or signers[0].attrib != {"name": "nuget.org", "serviceIndex": NUGET_INDEX}:
        raise ContractError("unexpected committed NuGet trust configuration")
    result = set()
    for cert in signers[0]:
        fingerprint = cert.get("fingerprint", "")
        if cert.tag != "certificate" or not _FINGERPRINT.fullmatch(fingerprint) or cert.attrib != {
            "fingerprint": fingerprint, "hashAlgorithm": "SHA256", "allowUntrustedRoot": "false",
        } or fingerprint in result:
            raise ContractError("unexpected committed NuGet certificate policy")
        result.add(fingerprint)
    if not result:
        raise ContractError("no permitted NuGet repository certificates")
    return frozenset(result)


def _identity(archive: dict[str, bytes], *, package: str, version: str) -> None:
    specs = [raw for name, raw in archive.items() if "/" not in name and name.lower().endswith(".nuspec")]
    if len(specs) != 1 or len(specs[0]) > 1024 * 1024 or b"\0" in specs[0]:
        raise ContractError("invalid root package metadata")
    specs[0].decode("utf-8-sig", errors="strict")
    if _parse_nuspec_identity(specs[0], "package nuspec") != (package, version):
        raise ContractError("package metadata differs from the exact selected identity")


def _repository_signer(output: bytes, identity: str, allowed: frozenset[str]) -> str:
    # Parse only the exact, English SDK 11.0.101 format. The repository
    # certificate block is distinct from author, chain and timestamp blocks.
    lines = output.decode("utf-8", errors="strict").splitlines()
    if [line for line in lines if re.fullmatch(r"Verifying [A-Za-z0-9._-]+", line)] != [
        f"Verifying {identity}"
    ] or [line for line in lines if line.startswith("Successfully verified package ")] != [
        f"Successfully verified package '{identity}'."
    ]:
        raise ContractError("SDK did not verify exactly the selected package")
    roles = [line for line in lines if line.startswith("Signature type: ")]
    if roles not in (["Signature type: Repository"], ["Signature type: Author", "Signature type: Repository"]):
        raise ContractError("SDK did not authenticate exactly one repository signature")
    position = lines.index("Signature type: Repository") + 1
    if position >= len(lines) or lines[position] != f"Service index: {NUGET_INDEX}":
        raise ContractError("SDK repository signature is not for canonical NuGet.org")
    blocks = [i for i in range(position + 1, len(lines)) if lines[i].strip() in _REPOSITORY_CERTIFICATE]
    if len(blocks) != 1:
        raise ContractError("SDK did not identify one repository signing certificate")
    expected = "primary signature" if len(roles) == 1 else "countersignature"
    if f"repository {expected} " not in lines[blocks[0]]:
        raise ContractError("SDK reported an unexpected repository signature role")
    certificate = []
    for line in lines[blocks[0] + 1:]:
        if not line.startswith("  "):
            break
        if line.startswith("  SHA256 hash: "):
            certificate.append(line.removeprefix("  SHA256 hash: "))
    if len(certificate) != 1 or certificate[0] not in allowed:
        raise ContractError("NuGet.org repository signer fingerprint is not permitted")
    return certificate[0]


def verify(data: bytes, package: str, version: str) -> dict[str, str]:
    """Authenticate the NuGet bytes and identify the actual repository signer."""
    package_id(package)
    expect_version(version, "package version")
    archive = _package_members(data, signed=True)
    _identity(archive, package=package, version=version)
    if len(archive[SIGNATURE]) > 4 * 1024 * 1024:
        raise ContractError("NuGet repository signature exceeds its size bound")
    root_value = os.environ.get("DOTNET_ROOT")
    root = Path(root_value) if root_value else Path("/usr/share/dotnet")
    if not root.is_absolute() or not (root / "sdk" / SDK / "dotnet.dll").is_file():
        raise ContractError("exact provisioned .NET SDK 11.0.101 is unavailable")
    dotnet = root / "dotnet"
    with tempfile.TemporaryDirectory(prefix="hexalith-repository-signature-") as directory:
        work = Path(directory)
        (work / "global.json").write_text(
            '{"sdk":{"version":"' + SDK + '","rollForward":"disable","allowPrerelease":false}}',
            encoding="ascii",
        )
        path = work / "package.nupkg"
        path.write_bytes(data)
        env = private_environment(work)
        # No inherited workflow path, proxy, plugin, credentials or source.
        env.update(PATH=os.defpath, LANG="C", LC_ALL="C", TMPDIR=directory, DOTNET_ROOT=str(root),
                   NUGET_CERT_REVOCATION_MODE="offline", DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE="true",
                   DOTNET_GENERATE_ASPNET_CERTIFICATE="false")
        try:
            result = bounded_process(
                [str(dotnet), "nuget", "verify", str(path), "--all", "--configfile", str(TRUST_CONFIG),
                 "--verbosity", "normal", "--force-english-output"],
                cwd=work, env=env, timeout=60,
            )
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            raise ContractError("SDK repository signature verification could not complete") from error
    if result.returncode:
        raise ContractError("SDK cryptographic signature verification failed")
    return {"package_id": package, "version": version, "sha256": sha256_bytes(data),
            "repository": NUGET_INDEX, "fingerprint_sha256": _repository_signer(
                result.stdout, f"{package}.{version}", _fingerprints())}


def _package_members(data: bytes, *, signed: bool) -> dict[str, bytes]:
    try:
        archive = members(data, require_signature=signed)
    except (zlib.error, lzma.LZMAError, EOFError) as error:
        raise ContractError("invalid NuGet package member compression") from error
    # Explicit directory records are not normalized package members. Reject
    # rather than silently dropping them from the byte comparison.
    with zipfile.ZipFile(io.BytesIO(data)) as container:
        if len(archive) != len(container.infolist()):
            raise ContractError("NuGet package has non-normalized directory entries")
    if any(name.rsplit("/", 1)[-1].casefold() == SIGNATURE and (name != SIGNATURE or not signed)
           for name in archive):
        raise ContractError("unexpected NuGet signature member")
    return archive


def compare_members(original: bytes, published: bytes, package: str, version: str) -> bool:
    """Compare every normalized member except the published root signature."""
    original_members = _package_members(original, signed=False)
    published_members = _package_members(published, signed=True)
    _identity(original_members, package=package, version=version)
    _identity(published_members, package=package, version=version)
    original_inventory = {name: (len(raw), sha256_bytes(raw)) for name, raw in original_members.items()}
    published_inventory = {name: (len(raw), sha256_bytes(raw)) for name, raw in published_members.items()
                           if name != SIGNATURE}
    return original_inventory == published_inventory
