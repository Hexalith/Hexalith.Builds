"""GitHub entry points for the fixed, currently offline-qualified roles."""

from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

# The runner uses -I. Import only the tree beside the pinned entry point.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from archive_scan import RAW_LIMIT
import attestation
from canonical import (
    ContractError,
    RELEASE_DEFINITION_FILES,
    canonical_bytes,
    expect_members,
    sha256_bytes,
)
from descriptor import BUILDS_REPOSITORY, FRONTCOMPOSER_REPOSITORY
import graph
import handoff
import protected_publisher as fixed
import publication


def _path(name: str) -> Path:
    value = os.environ.get(name)
    if not value:
        raise ContractError(f"required fixed-role input {name} is empty")
    path = Path(value).resolve()
    roots = [Path(os.environ[key]).resolve() for key in ("GITHUB_WORKSPACE", "RUNNER_TEMP") if os.environ.get(key)]
    if not any(root in path.parents for root in roots):
        raise ContractError(f"fixed-role input {name} escapes the workspace and runner temp")
    return path


def _read(name: str, limit: int = fixed.MAX_JSON) -> bytes:
    path = _path(name)
    if not path.is_file():
        raise ContractError(f"fixed-role input {name} is not a regular file")
    with path.open("rb") as stream:
        return publication._read_limited(stream, limit)


def _optional(name: str) -> bytes | None:
    return _read(name) if os.environ.get(name) else None


def _json(name: str) -> dict:
    return attestation.load_json_object(_read(name), name)


def _reader() -> graph.GitDirectoryReader:
    base = _path("FIXED_OBJECT_STORE")
    stores = {"/".join(path.relative_to(base).parts): path for path in base.glob("github.com/*/*") if path.is_dir()}
    if not stores or any(not path.resolve().is_relative_to(base) for path in stores.values()):
        raise ContractError("object store must contain only local repository inputs")
    return graph.GitDirectoryReader(stores)


def _evidence_output(artifact_name: str, files: Mapping[str, bytes]) -> None:
    directory = Path(tempfile.mkdtemp(prefix="hexalith-evidence-", dir=os.environ["RUNNER_TEMP"]))
    for name, payload in files.items():
        (directory / name).write_bytes(payload)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"artifact-name={artifact_name}\nartifact-path={directory}\n")


def _candidate_inputs(reader: graph.ObjectReader) -> dict:
    context = expect_members(
        _json("FIXED_CANDIDATE_COORDINATES"),
        {"archive_sha256", "ci_sha256", "ci_run", "quality_run", "policy_projection"},
        "authenticated candidate coordinates",
    )
    from descriptor import validate_policy_projection

    policy = validate_policy_projection(context["policy_projection"])
    return {
        **context,
        "archive": _read("FIXED_ARCHIVE", RAW_LIMIT),
        "ci_raw": _read("FIXED_CI"),
        "policy_raw": reader.blob(policy["repository"], policy["commit"], policy["path"], fixed.MAX_JSON),
    }


def _definition_fingerprints(reader: graph.ObjectReader, run: fixed.ReleaseRun) -> dict[str, str]:
    prefix = "references/Hexalith.Builds"
    link = [
        oid for mode, oid, path in reader.ls_tree(FRONTCOMPOSER_REPOSITORY, run.candidate)
        if mode == "160000" and path == prefix
    ]
    if len(link) != 1:
        raise ContractError("candidate objects have no exact development Builds gitlink")
    result = {}
    for path in RELEASE_DEFINITION_FILES:
        if path.startswith(prefix + "/"):
            blob = reader.blob(BUILDS_REPOSITORY, link[0], path.removeprefix(prefix + "/"), fixed.MAX_JSON)
        else:
            blob = reader.blob(FRONTCOMPOSER_REPOSITORY, run.candidate, path, fixed.MAX_JSON)
        result[path] = sha256_bytes(blob)
    return result


def _verify(run: fixed.ReleaseRun) -> None:
    snapshot = fixed.verify_publication_candidate(run=run, **_candidate_inputs(_reader()))
    subjects = attestation.subject_checksums([
        (row["asset_name"], row["sha256"]) for row in snapshot.descriptor["files"] if row["role"] == "package"
    ])
    directory = Path(tempfile.mkdtemp(prefix="hexalith-candidate-", dir=os.environ["RUNNER_TEMP"]))
    path = directory / "subject-checksums.txt"
    path.write_bytes(subjects)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"subject-checksums={path}\n")
        output.write(f"descriptor-sha256={sha256_bytes(snapshot.members[fixed.DESCRIPTOR_NAME])}\n")


def _unqualified(*_args):
    raise ContractError("hosted protected credential exchange and marker acknowledgment are not connected in this offline candidate")


def _release_artifacts(run: fixed.ReleaseRun) -> list:
    listing = expect_members(_json("FIXED_RELEASE_ARTIFACTS"), {"release_run", "artifacts"}, "Release artifact listing")
    if handoff._validate_release_run_coordinate(listing["release_run"], "artifact listing Release") != run.coordinate():
        raise ContractError("artifact listing does not bind the authenticated Release")
    return listing["artifacts"]


def _publish(run: fixed.ReleaseRun) -> None:
    # Construct the reader lazily so even invalid inputs get a terminal record.
    class LocalObjects:
        reader: graph.GitDirectoryReader | None = None

        def backend(self):
            if self.reader is None:
                self.reader = _reader()
            return self.reader

        def ls_tree(self, *args):
            return self.backend().ls_tree(*args)

        def blob(self, *args):
            return self.backend().blob(*args)

    reader = LocalObjects()

    fixed.publish_domain_release(
        run=run,
        read_candidate=lambda: _candidate_inputs(reader),
        publish_gate=os.environ.get("FIXED_PUBLICATION_GATE"),
        builds_execution_sha=os.environ.get("FIXED_BUILDS_SHA", ""),
        read_approvals=lambda: _json("FIXED_APPROVALS"),
        read_authorization=lambda: (
            _optional("FIXED_BUNDLE"),
            _json("FIXED_FALLBACK") if os.environ.get("FIXED_FALLBACK") else None,
        ),
        definition_fingerprints=lambda: _definition_fingerprints(reader, run),
        environment=os.environ,
        token="",
        now=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        ports=fixed.PublisherPorts(
            object_reader=reader,
            list_run_artifacts=_release_artifacts,
            exchange=_unqualified,
            transport=publication.Transport(),
            upload_marker=_unqualified,
            terminal=_evidence_output,
        ),
    )


def _emit(run: fixed.ReleaseRun) -> None:
    source = expect_members(
        _json("FIXED_CI_COORDINATES"), {"ci_run", "ci_sha256", "ci_absence"}, "authenticated CI source"
    )
    files = handoff.emit_authenticated_handoff(
        _json("FIXED_HANDOFF"),
        release_run=run.coordinate(),
        candidate=run.candidate,
        ci_raw=_optional("FIXED_CI"),
        publisher_raw=_optional("FIXED_PUBLISHER_RESULT"),
        marker_archive=_optional("FIXED_MARKER"),
        **source,
    )
    target = run.artifact_name("release-verification-handoff")
    publication.verify_run_artifacts_clean(
        _release_artifacts(run),
        allowed_existing={
            run.artifact_name(prefix)
            for prefix in ("publication-candidate", "publication-started", "release-publisher-evidence")
        },
        forbidden_names={target},
    )
    _evidence_output(target, files)


def main(role: str) -> int:
    try:
        # This token is literal in each composite, never derived from inputs.
        roles = {"verify": _verify, "publish": _publish, "emit": _emit}
        roles[role](fixed.ReleaseRun.from_runner(os.environ))
    except (ContractError, OSError, UnicodeError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in {"verify", "publish", "emit"}:
        sys.exit("expected one fixed action role")
    sys.exit(main(sys.argv[1]))
