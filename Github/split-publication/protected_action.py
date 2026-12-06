"""GitHub entry points for the fixed publication roles."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

# The runner uses -I. Import only the tree beside the pinned entry point.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from archive_scan import MAX_MEMBER_UNCOMPRESSED, MAX_MEMBERS, RAW_LIMIT
import attestation
from canonical import (
    ContractError,
    RELEASE_DEFINITION_FILES,
    canonical_bytes,
    expect_asset_name,
    expect_members,
    expect_safe_integer,
    expect_sha256,
    sha256_bytes,
)
from cryptographic_attestation import FRONTCOMPOSER_SLUG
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


def _outputs(**values: str) -> None:
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        for name, value in values.items():
            if "\n" in value or "\r" in value:
                raise ContractError("fixed-role output is not a single line")
            output.write(f"{name.replace('_', '-')}={value}\n")


def _evidence_output(artifact_name: str, files: Mapping[str, bytes]) -> None:
    directory = Path(tempfile.mkdtemp(prefix="hexalith-evidence-", dir=os.environ["RUNNER_TEMP"]))
    for name, payload in files.items():
        (directory / name).write_bytes(payload)
    _outputs(artifact_name=artifact_name, artifact_path=str(directory))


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


def _release_artifacts(run: fixed.ReleaseRun) -> list:
    listing = expect_members(_json("FIXED_RELEASE_ARTIFACTS"), {"release_run", "artifacts"}, "Release artifact listing")
    if handoff._validate_release_run_coordinate(listing["release_run"], "artifact listing Release") != run.coordinate():
        raise ContractError("artifact listing does not bind the authenticated Release")
    return listing["artifacts"]


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _identifier(value: str, context: str) -> int:
    if not value.isascii() or not value.isdecimal() or value.startswith("0") or len(value) > 16:
        raise ContractError(f"{context} must be a positive GitHub identifier")
    return expect_safe_integer(int(value), context, minimum=1)


def _token() -> str:
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        raise ContractError("protected publisher requires the caller GitHub token")
    return token


def _api_object(transport: publication.Transport, url: str, token: str, context: str) -> dict:
    response = transport.request(
        "GET", url, {**publication.artifact_request_headers(token), "cache-control": "no-cache",
                     "x-github-api-version": "2022-11-28"}, None,
    )
    if response.status != 200:
        raise ContractError(f"{context} could not be authenticated (HTTP {response.status})")
    return attestation.load_json_object(response.body, context)


def _fresh_run_artifacts(run: fixed.ReleaseRun) -> list:
    # Validate the independently acquired run coordinate as well as asking the
    # service again. A stale input listing cannot authorize a second exchange.
    supplied = _release_artifacts(run)
    base = f"{publication.GITHUB_API}/repos/{FRONTCOMPOSER_SLUG}/actions"
    current = _api_object(
        publication.UrllibTransport(fixed.MAX_JSON), f"{base}/runs/{run.run_id}/artifacts?per_page=100",
        _token(), "current Release artifact listing",
    )
    artifacts = current.get("artifacts")
    total = expect_safe_integer(current.get("total_count"), "Release artifact count", minimum=0)
    if not isinstance(artifacts, list) or not isinstance(supplied, list) or len(artifacts) != total or total > 100:
        raise ContractError("Release artifact listing is incomplete")
    if any(not isinstance(artifact, dict) or not isinstance(artifact.get("name"), str)
           for artifact in [*supplied, *artifacts]):
        raise ContractError("Release artifact listing has an invalid name")
    if sorted(row["name"] for row in artifacts) != sorted(row["name"] for row in supplied):
        raise ContractError("current Release artifacts differ from the independently acquired listing")
    return artifacts


def _private_directory(path: Path) -> Path:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ContractError("publisher state is not a private runner directory")
    return path


def _state() -> Path:
    path = Path(os.environ.get("FIXED_STATE", ""))
    root = Path(os.environ["RUNNER_TEMP"]).resolve()
    if path.parent != root or not path.name.startswith("hexalith-publisher-"):
        raise ContractError("publisher state is not in this runner's private temp")
    return _private_directory(path)


def _store(path: Path, payload: bytes) -> None:
    # Atomically replace the journal so a failed step cannot leave a partial
    # terminal record. mkstemp also makes every staged file mode 0600.
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".write-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def _load(path: Path, limit: int = fixed.MAX_JSON) -> bytes:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise ContractError("publisher state contains a nonprivate file")
        return publication._read_limited(stream, limit)


def _bound_json(path: Path, output: str, run: fixed.ReleaseRun, fields: set[str]) -> dict:
    raw = _load(path)
    if sha256_bytes(raw) != expect_sha256(os.environ.get(output), output):
        raise ContractError(f"{path.name} differs from the authorized step output")
    doc = expect_members(
        attestation.load_json_object(raw, path.name), {"release_run", "candidate", *fields}, path.name,
    )
    _require_run(doc, run)
    return doc


def _require_run(value: dict, run: fixed.ReleaseRun) -> None:
    if (
        handoff._validate_release_run_coordinate(value["release_run"], "staged Release") != run.coordinate()
        or value["candidate"] != run.candidate
    ):
        raise ContractError("staged publisher state does not bind this Release attempt")


def _journal(directory: Path, record: dict) -> None:
    _store(directory / fixed.RESULT_NAME, canonical_bytes(handoff.build_publisher_result(record)))


def _record(directory: Path, run: fixed.ReleaseRun) -> dict:
    value = handoff.build_publisher_result(
        attestation.load_json_object(_load(directory / fixed.RESULT_NAME), "staged terminal result")
    )
    _require_run(value, run)
    return value


def _prepare(run: fixed.ReleaseRun) -> None:
    root = Path(os.environ["RUNNER_TEMP"]).resolve()
    directory = Path(tempfile.mkdtemp(prefix="hexalith-publisher-", dir=root))
    record, evidence = fixed.new_result(run), {}
    _journal(directory, record)
    _outputs(state=str(directory))

    # Do not open input files before the deny-only gate and replay checks.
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
    try:
        prepared = fixed.prepare_publication(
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
            now=_now,
            object_reader=reader,
            list_run_artifacts=_fresh_run_artifacts,
            record=record,
            evidence=evidence,
        )
        assets = directory / "assets"
        assets.mkdir(mode=0o700)
        for name, payload in prepared.assets.items():
            _store(assets / expect_asset_name(name, "authorized asset"), payload)
        metadata = canonical_bytes({
            "release_run": run.coordinate(),
            "candidate": run.candidate,
            "nuget_user": prepared.nuget_user,
            "plan": prepared.plan,
            "notes": prepared.notes,
            "packages": [[identity, name] for identity, name, _ in prepared.packages],
            "asset_sha256": {name: sha256_bytes(payload) for name, payload in prepared.assets.items()},
        })
        _store(directory / "prepared.json", metadata)
    finally:
        for name, payload in evidence.items():
            _store(directory / name, payload)
        _journal(directory, record)

    _outputs(prepared_sha256=sha256_bytes(metadata), nuget_user=prepared.nuget_user)


def _prepared(directory: Path, run: fixed.ReleaseRun) -> fixed.PreparedPublication:
    doc = _bound_json(
        directory / "prepared.json", "FIXED_PREPARED_SHA", run,
        {"plan", "notes", "nuget_user", "packages", "asset_sha256"},
    )
    plan = expect_members(doc["plan"], {"version", "tag", "release_name", "assets"}, "staged publication plan")
    digests = doc["asset_sha256"]
    if (not isinstance(digests, dict) or len(digests) > MAX_MEMBERS + 5 or sorted(digests) != plan["assets"]):
        raise ContractError("staged asset inventory differs from the authorized plan")
    assets: dict[str, bytes] = {}
    base = _private_directory(directory / "assets")
    for name, expected in digests.items():
        limit = RAW_LIMIT if name == run.artifact_name("publication-candidate") + ".zip" else MAX_MEMBER_UNCOMPRESSED
        payload = _load(base / expect_asset_name(name, "staged asset"), limit)
        if sha256_bytes(payload) != expect_sha256(expected, "staged asset digest"):
            raise ContractError(f"staged asset {name} differs from its authorized bytes")
        assets[name] = payload
    packages = [(identity, name, assets[name]) for identity, name in doc["packages"]]
    return fixed.PreparedPublication(doc["nuget_user"], plan, doc["notes"], packages, assets)


def _probe(run: fixed.ReleaseRun) -> None:
    if os.environ.get("FIXED_NUGET_KEY_AVAILABLE") != "true":
        raise ContractError("credential exchange did not return a temporary key")
    directory = _state()
    prepared = _prepared(directory, run)
    token = _token()
    destinations = publication.validate_hosted_destinations(publication.probe_publication(
        transport=publication.UrllibTransport(fixed.MAX_JSON), token=token,
        repository_slug=FRONTCOMPOSER_SLUG, plan=prepared.plan, packages=prepared.packages, include_drafts=True,
    ))
    marker = fixed.marker_bytes(run, prepared.plan, _now())
    path = directory / fixed.MARKER_NAME
    _store(path, marker)
    probe = canonical_bytes({
        "release_run": run.coordinate(), "candidate": run.candidate,
        "prepared_sha256": os.environ["FIXED_PREPARED_SHA"], "destinations": destinations,
        "marker_sha256": sha256_bytes(marker),
    })
    _store(directory / "probed.json", probe)
    _outputs(probed_sha256=sha256_bytes(probe), marker_name=run.artifact_name("publication-started"), marker_path=str(path))


def _acknowledge_marker(run: fixed.ReleaseRun, expected: bytes, token: str) -> None:
    artifact_id = _identifier(os.environ.get("FIXED_MARKER_ID", ""), "uploaded marker ID")
    # The pinned action returns a hex digest; GitHub's authenticated REST
    # metadata returns the same digest with its sha256: algorithm prefix.
    archive_digest = expect_sha256(os.environ.get("FIXED_MARKER_DIGEST"), "uploaded marker digest")
    repository_id = _identifier(os.environ.get("GITHUB_REPOSITORY_ID", ""), "Release repository ID")
    url = f"{publication.GITHUB_API}/repos/{FRONTCOMPOSER_SLUG}/actions/artifacts/{artifact_id}"
    document = _api_object(publication.UrllibTransport(fixed.MAX_JSON), url, token, "uploaded marker metadata")
    workflow = document.get("workflow_run")
    name = run.artifact_name("publication-started")
    if (
        expect_safe_integer(document.get("id"), "authenticated marker ID", minimum=1) != artifact_id
        or document.get("name") != name
        or document.get("expired") is not False
        or document.get("digest") != "sha256:" + archive_digest
        or not isinstance(workflow, dict)
        or expect_safe_integer(workflow.get("id"), "marker workflow run ID", minimum=1) != run.run_id
        or expect_safe_integer(workflow.get("repository_id"), "marker repository ID", minimum=1) != repository_id
        or expect_safe_integer(workflow.get("head_repository_id"), "marker head repository ID", minimum=1) != repository_id
        or workflow.get("head_branch") != "main"
        or workflow.get("head_sha") != run.candidate
    ):
        raise ContractError("uploaded marker metadata does not bind the authenticated artifact and Release")
    # The run attempt is not in the service metadata. It is bound by the exact
    # run-attempt name and the exact marker bytes in the authenticated ZIP.
    archive = publication.download_archive(url + "/zip", token, handoff.MARKER_ARCHIVE_LIMIT)
    raw, marker = handoff.authenticate_marker_archive(archive, archive_digest)
    _require_run(marker, run)
    if raw != expected:
        raise ContractError("uploaded marker does not contain the exact staged bytes")


def _publish(run: fixed.ReleaseRun) -> None:
    key = fixed.usable_key(os.environ.pop("FIXED_NUGET_KEY", None))
    directory = _state()
    probe = _bound_json(
        directory / "probed.json", "FIXED_PROBED_SHA", run, {"prepared_sha256", "destinations", "marker_sha256"},
    )
    if probe["prepared_sha256"] != os.environ["FIXED_PREPARED_SHA"]:
        raise ContractError("collision check does not bind the authorized preparation")
    destinations = publication.validate_hosted_destinations(probe["destinations"])
    marker = _load(directory / fixed.MARKER_NAME, handoff.MARKER_LIMIT)
    if sha256_bytes(marker) != expect_sha256(probe["marker_sha256"], "staged marker digest"):
        raise ContractError("staged marker differs from the post-probe marker")

    record = _record(directory, run)
    if record["publication_started"] or record["github_release_id"] is not None:
        raise ContractError("publisher has already entered the writer for this Release attempt")
    token = _token()
    _acknowledge_marker(run, marker, token)
    record.update(publication_started=True, prepublication_denial=None)
    _journal(directory, record)
    prepared = _prepared(directory, run)

    def retain_draft(release_id: int) -> None:
        record["github_release_id"] = release_id
        _journal(directory, record)

    publication.write_publication(
        transport=publication.UrllibTransport(), token=token, nuget_api_key=key,
        repository_slug=FRONTCOMPOSER_SLUG, candidate=run.candidate, plan=prepared.plan, notes=prepared.notes,
        packages=prepared.packages, assets=sorted(prepared.assets.items()), destinations=destinations,
        fixed_release_record=retain_draft, multipart_nuget=True,
    )
    fixed.record_success(record, prepared)
    _journal(directory, record)


def _terminal(run: fixed.ReleaseRun) -> None:
    record = fixed.new_result(run)
    evidence: dict[str, bytes] = {}
    try:
        if os.environ.get("FIXED_STATE"):
            directory = _state()
            record = _record(directory, run)
            attestation_record = record["attestation"]
            auth = (attestation_record["bundle"] or attestation_record["fallback"]) if attestation_record else None
            for item in (record["manifest"], auth):
                if item is not None:
                    name = expect_asset_name(item["path"], "terminal evidence")
                    raw = _load(directory / name)
                    if sha256_bytes(raw) != item["sha256"]:
                        raise ContractError(f"retained evidence {name} differs from its terminal digest")
                    evidence[name] = raw
    finally:
        _evidence_output(
            run.artifact_name("release-publisher-evidence"),
            {**evidence, fixed.RESULT_NAME: canonical_bytes(record)},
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
        roles = {
            "verify": _verify, "prepare": _prepare, "probe": _probe,
            "publish": _publish, "terminal": _terminal, "emit": _emit,
        }
        roles[role](fixed.ReleaseRun.from_runner(os.environ))
    except (ContractError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in {"verify", "prepare", "probe", "publish", "terminal", "emit"}:
        sys.exit("expected one fixed action role")
    sys.exit(main(sys.argv[1]))
