"""Unit tests for exact-source container backfill verification and publication."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
import zipfile
from unittest.mock import Mock

LIB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LIB))
import container_backfill as backfill
import oci_archive
from release_draft import release_body
from release_state import ReleaseError


REPO = "Hexalith/Hexalith.EventStore"
SHA = "dd6675c3b4fb612bd29273fde91205a95ca1d435"
HEAD_SHA = "24d45217c424d45217c424d45217c424d45217c4"
VERSION = "7.1.0"
PROJECT = "src/Hexalith.EventStore/Hexalith.EventStore.csproj"
IMAGE = "eventstore"
CREATED = "2026-12-17T18:30:00Z"


def make_single_platform_oci_tar(*, revision: str = SHA, version: str = VERSION,
                                 repository: str = REPO, name: str = IMAGE,
                                 created: str = CREATED) -> tuple[bytes, dict]:
    layer = b"synthetic-layer-bytes"
    layer_digest = oci_archive.sha256(layer)
    config = json.dumps({
        "os": "linux",
        "architecture": "amd64",
        "config": {
            "Labels": {
                "org.opencontainers.image.source": "https://github.com/" + repository,
                "org.opencontainers.image.revision": revision,
                "org.opencontainers.image.version": version,
                "org.opencontainers.image.created": created,
                "org.opencontainers.artifact.created": created,
            }
        },
        "rootfs": {"type": "layers", "diff_ids": [layer_digest]},
    }, separators=(",", ":")).encode()
    config_digest = oci_archive.sha256(config)
    manifest = json.dumps({
        "schemaVersion": 2,
        "mediaType": oci_archive.MANIFEST,
        "config": {"mediaType": oci_archive.CONFIG, "digest": config_digest, "size": len(config)},
        "layers": [{"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", "digest": layer_digest, "size": len(layer)}],
    }, separators=(",", ":")).encode()
    manifest_digest = oci_archive.sha256(manifest)
    index = json.dumps({
        "schemaVersion": 2,
        "mediaType": oci_archive.INDEX,
        "manifests": [{
            "mediaType": oci_archive.MANIFEST,
            "digest": manifest_digest,
            "size": len(manifest),
            "platform": {"os": "linux", "architecture": "amd64"},
        }],
    }, separators=(",", ":")).encode()
    index_digest = oci_archive.sha256(index)
    files = {
        "oci-layout": b'{"imageLayoutVersion":"1.0.0"}',
        "index.json": json.dumps({
            "schemaVersion": 2,
            "manifests": [{
                "mediaType": oci_archive.INDEX,
                "digest": index_digest,
                "size": len(index),
                "annotations": {"org.opencontainers.image.ref.name": f"{name}:{version}"},
            }],
        }, separators=(",", ":")).encode(),
        "blobs/sha256/" + index_digest[7:]: index,
        "blobs/sha256/" + manifest_digest[7:]: manifest,
        "blobs/sha256/" + config_digest[7:]: config,
        "blobs/sha256/" + layer_digest[7:]: layer,
    }
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for member, data in sorted(files.items()):
            info = tarfile.TarInfo(member)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    tar_bytes = buffer.getvalue()
    graph = oci_archive.inspect_archive(
        io.BytesIO(tar_bytes), revision=revision, version=version,
        repository=repository, name=name, platforms=["linux/amd64"], created=created)
    return tar_bytes, graph


def make_backfill_zip(tar_bytes: bytes, graph: dict, **overrides) -> tuple[bytes, str]:
    manifest = {
        "schema": backfill.SCHEMA,
        "repository": REPO,
        "sha": SHA,
        "version": VERSION,
        "project": PROJECT,
        "created": CREATED,
        "container": {
            "name": IMAGE,
            "path": backfill.ARCHIVE_MEMBER,
            "platforms": graph["platforms"],
            "root": graph["root"],
            "children": graph["children"],
        },
    }
    manifest.update(overrides)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr(backfill.MANIFEST_MEMBER, json.dumps(manifest, indent=2) + "\n")
        archive.writestr(backfill.ARCHIVE_MEMBER, tar_bytes)
    payload = buffer.getvalue()
    return payload, "sha256:" + hashlib.sha256(payload).hexdigest()


class FakeApi:
    def __init__(self, responses: dict[str, object], artifact_payload: bytes = b""):
        self.repository = REPO
        self.responses = responses
        self.artifact_payload = artifact_payload

    def clock(self) -> float:
        return 0.0

    def get(self, path: str, deadline=None):
        if path not in self.responses:
            raise AssertionError(f"unexpected API path: {path}")
        return self.responses[path]

    def artifact_bytes(self, artifact_id: int) -> bytes:
        return self.artifact_payload


def valid_release_responses(*, containers=(), immutable=True, draft=False, sha=SHA, compare_status="ahead"):
    body = release_body(
        "# 7.1.0\n", sha=sha, run_id=49654755024, artifact_id=16938276663,
        digest="sha256:" + "a" * 64,
        inventory={"packages": ["Hexalith.EventStore.Gateway"], "containers": list(containers)})
    return {
        f"/repos/{REPO}/releases/tags/v{VERSION}": {
            "id": 483981421,
            "tag_name": f"v{VERSION}",
            "target_commitish": sha,
            "draft": draft,
            "prerelease": False,
            "immutable": immutable,
            "author": {"login": "github-actions[bot]"},
            "body": body,
        },
        f"/repos/{REPO}/git/matching-refs/tags/v{VERSION}": [{
            "ref": f"refs/tags/v{VERSION}",
            "object": {"type": "commit", "sha": sha},
        }],
        f"/repos/{REPO}/compare/{sha}...main": {"status": compare_status},
    }


class ContainerBackfillTests(unittest.TestCase):
    def test_validate_inputs_accepts_exact_backfill_tuple_and_rejects_bad_values(self):
        rids, platforms = backfill.validate_inputs(
            version=VERSION, sha=SHA, container_repository=IMAGE,
            runtimes="linux-x64", project=PROJECT)
        self.assertEqual(("linux-x64",), rids)
        self.assertEqual(["linux/amd64"], platforms)
        for kwargs in (
            dict(version="7.1.0-preview.1", sha=SHA, container_repository=IMAGE, runtimes="linux-x64", project=PROJECT),
            dict(version=VERSION, sha="deadbeef", container_repository=IMAGE, runtimes="linux-x64", project=PROJECT),
            dict(version=VERSION, sha=SHA, container_repository="Bad/Name", runtimes="linux-x64", project=PROJECT),
            dict(version=VERSION, sha=SHA, container_repository=IMAGE, runtimes="linux-x64;linux-x64", project=PROJECT),
            dict(version=VERSION, sha=SHA, container_repository=IMAGE, runtimes="linux-x64", project="../escape.csproj"),
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ReleaseError):
                    backfill.validate_inputs(**kwargs)

    def test_verify_existing_release_requires_immutable_package_only_bot_release(self):
        api = FakeApi(valid_release_responses())
        info = backfill.verify_existing_release(api, version=VERSION, sha=SHA)
        self.assertEqual(483981421, info["release_id"])
        self.assertEqual("v7.1.0", info["tag"])

        for label, overrides in (
            ("existing-containers", {"containers": ["eventstore"]}),
            ("mutable-release", {"immutable": False}),
            ("draft-release", {"draft": True}),
            ("not-ancestor", {"compare_status": "diverged"}),
        ):
            with self.subTest(label=label):
                with self.assertRaises(ReleaseError):
                    backfill.verify_existing_release(FakeApi(valid_release_responses(**overrides)),
                                                     version=VERSION, sha=SHA)

    def test_publish_backfill_authenticates_artifact_and_invokes_publisher(self):
        tar_bytes, graph = make_single_platform_oci_tar()
        payload, digest = make_backfill_zip(tar_bytes, graph)
        responses = valid_release_responses()
        responses[f"/repos/{REPO}/actions/runs/999001"] = {
            "id": 999001,
            "path": backfill.WORKFLOW_PATH,
            "event": "workflow_dispatch",
            "head_branch": "main",
            "head_sha": HEAD_SHA,
        }
        responses[f"/repos/{REPO}/actions/artifacts/888002"] = {
            "id": 888002,
            "expired": False,
            "digest": digest,
            "workflow_run": {"id": 999001},
        }
        published = []

        def fake_publisher(archive_path, name, version, parsed_graph, username, password):
            self.assertTrue(archive_path.is_file())
            self.assertEqual(IMAGE, name)
            self.assertEqual(VERSION, version)
            self.assertEqual(graph["root"], parsed_graph["root"])
            self.assertEqual("hexalith-eventstore-publish", username)
            self.assertEqual("secret-token", password)
            published.append(parsed_graph["root"])

        outcome = backfill.publish_backfill(
            FakeApi(responses, artifact_payload=payload),
            version=VERSION, sha=SHA, container_repository=IMAGE, runtimes="linux-x64",
            artifact_id="888002", artifact_digest=digest, artifact_run="999001",
            workflow_ref=f"{REPO}/{backfill.WORKFLOW_PATH}@refs/heads/main",
            head_sha=HEAD_SHA, username="hexalith-eventstore-publish", password="secret-token",
            publisher=fake_publisher)
        self.assertEqual([graph["root"]], published)
        self.assertEqual(f"registry.hexalith.com/eventstore@{graph['root']}", outcome["immutableReference"])
        self.assertEqual(SHA, outcome["sourceRevision"])
        self.assertEqual(["linux/amd64"], outcome["platforms"])

    def test_publish_backfill_rejects_tampered_artifact_digest(self):
        tar_bytes, graph = make_single_platform_oci_tar()
        payload, digest = make_backfill_zip(tar_bytes, graph)
        responses = valid_release_responses()
        responses[f"/repos/{REPO}/actions/runs/999001"] = {
            "id": 999001,
            "path": backfill.WORKFLOW_PATH,
            "event": "workflow_dispatch",
            "head_branch": "main",
            "head_sha": HEAD_SHA,
        }
        responses[f"/repos/{REPO}/actions/artifacts/888002"] = {
            "id": 888002,
            "expired": False,
            "digest": digest,
            "workflow_run": {"id": 999001},
        }
        with self.assertRaisesRegex(ReleaseError, "SHA-256 mismatch"):
            backfill.publish_backfill(
                FakeApi(responses, artifact_payload=payload + b"x"),
                version=VERSION, sha=SHA, container_repository=IMAGE, runtimes="linux-x64",
                artifact_id="888002", artifact_digest=digest, artifact_run="999001",
                workflow_ref=f"{REPO}/{backfill.WORKFLOW_PATH}@refs/heads/main",
                head_sha=HEAD_SHA, username="u", password="p",
                publisher=lambda *a, **kw: self.fail("must not publish tampered artifact"))


class ReaderBackfillTests(unittest.TestCase):
    def setUp(self):
        self.repo = "Hexalith/Hexalith.Tenants"
        self.sha = "8e5b12d4081e4c1ce9695d299fd028054745fcda"
        self.project = "src/Hexalith.Tenants.Api/Hexalith.Tenants.Api.csproj"
        self.target = dict(version="8.2.0", sha=self.sha, container_repository="tenants-api",
                           runtimes="linux-x64", project=self.project)
        self.inventory = {"containers": ["tenants"], "packages": [
            "Hexalith.Tenants." + name for name in ("Aspire", "Client", "Contracts", "Server", "Testing")]}
        self.pins = {"Hexalith.EventStore." + name: "7.2.0"
                     for name in ("Client", "Contracts", "RestApi.Generators", "ServiceDefaults")}

    def api(self, inventory=None):
        body = release_body(
            "# 8.2.0", sha=self.sha, run_id=50511871804, artifact_id=17319498101,
            digest="sha256:1bf8f831f48da9ae18edffc4c00f61b04ab3366907917de6361686172a02e6e2",
            inventory=inventory or self.inventory)
        base = f"/repos/{self.repo}"
        api = FakeApi({
            base + "/releases/tags/v8.2.0": {
                "id": 489324127, "tag_name": "v8.2.0", "target_commitish": self.sha,
                "draft": False, "prerelease": False, "immutable": True,
                "author": {"login": "github-actions[bot]"}, "body": body},
            base + "/git/matching-refs/tags/v8.2.0": [{
                "ref": "refs/tags/v8.2.0", "object": {"type": "commit", "sha": self.sha}}],
            base + f"/compare/{self.sha}...main": {"status": "ahead"},
        })
        api.repository = self.repo
        return api

    def test_only_exact_addition_is_eligible(self):
        info = backfill.verify_existing_release(self.api(), **self.target)
        self.assertEqual(489324127, info["release_id"])
        for field, value in (("container_repository", "tenants"), ("container_repository", "another"),
                             ("version", "8.2.1"), ("sha", SHA), ("project", PROJECT),
                             ("runtimes", "linux-arm64")):
            with self.subTest(field=field, value=value), self.assertRaises(ReleaseError):
                backfill.verify_existing_release(self.api(), **{**self.target, field: value})
        for changed in ({"containers": []}, {"containers": ["tenants", "tenants-api"]},
                        {"containers": ["another"]}, {"packages": ["Hexalith.Tenants.Server"]}):
            with self.subTest(changed=changed), self.assertRaisesRegex(ReleaseError, "inventory"):
                backfill.verify_existing_release(self.api({**self.inventory, **changed}), **self.target)
        api = self.api()
        release = api.responses[f"/repos/{self.repo}/releases/tags/v8.2.0"]
        release["body"] = release["body"].replace("17319498101", "17319498102")
        with self.assertRaisesRegex(ReleaseError, "original artifact"):
            backfill.verify_existing_release(api, **self.target)

    def test_every_restore_target_requires_all_four_packages_including_private_generator(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / Path(self.project).parent / "obj/project.assets.json"
            path.parent.mkdir(parents=True)
            packages = {f"{name}/{v}": {"type": "package"} for name, v in self.pins.items()}
            identity = {"restore": {"projectPath": str(root / self.project)}}
            path.write_text(json.dumps({"project": {"restore": {"projectPath": "other"}},
                                        "targets": {"net11.0": packages}}))
            with self.assertRaisesRegex(ReleaseError, "restore project"):
                backfill.reader_dependencies(root, self.project)
            for name in self.pins:
                for mutation in ("missing", "drift", "project", "duplicate", "valid"):
                    target = packages.copy()
                    key = f"{name}/7.2.0"
                    if mutation in ("missing", "drift"):
                        del target[key]
                    if mutation in ("drift", "duplicate"):
                        target[f"{name}/7.4.0"] = {"type": "package"}
                    if mutation == "project":
                        target[key] = {"type": "project"}
                    path.write_text(json.dumps({"project": identity, "targets": {
                        "net11.0": packages, "net11.0/linux-x64": target}}))
                    with self.subTest(name=name, mutation=mutation):
                        if mutation == "valid":
                            self.assertEqual(self.pins, backfill.reader_dependencies(root, self.project))
                        else:
                            with self.assertRaises(ReleaseError):
                                backfill.reader_dependencies(root, self.project)

    def test_reader_artifact_must_match_the_reviewed_build_and_revision(self):
        api = self.api()
        digest = "sha256:" + "a" * 64
        run = {"id": 99, "path": backfill.WORKFLOW_PATH, "event": "workflow_dispatch",
               "head_branch": "main", "head_sha": HEAD_SHA, "status": "completed", "conclusion": "success"}
        artifact = {"id": 88, "name": "hexalith-container-backfill", "expired": False,
                    "digest": digest, "workflow_run": {"id": 99}}
        base = f"/repos/{self.repo}/actions"
        api.responses[f"{base}/runs/99"] = run
        api.responses[f"{base}/artifacts/88"] = artifact

        def verify():
            backfill.authenticate_backfill_run(
                api, artifact_run=99, artifact_id=88, artifact_digest=digest,
                workflow_ref=f"{self.repo}/{backfill.WORKFLOW_PATH}@refs/heads/main", head_sha=HEAD_SHA)

        verify()
        for field, value in (("id", 100), ("head_sha", SHA), ("head_branch", "feature")):
            with self.subTest(field=field), self.assertRaisesRegex(ReleaseError, "producing run identity"):
                api.responses[f"{base}/runs/99"] = {**run, field: value}
                verify()
        api.responses[f"{base}/runs/99"] = run
        for field, value in (("id", 89), ("workflow_run", {"id": 100}),
                             ("expired", True), ("digest", "sha256:" + "b" * 64)):
            with self.subTest(field=field), self.assertRaisesRegex(ReleaseError, "artifact metadata"):
                api.responses[f"{base}/artifacts/88"] = {**artifact, field: value}
                verify()

    def test_only_completed_reviewed_reader_build_reaches_absent_only_publisher(self):
        archive, graph = make_single_platform_oci_tar(
            repository=self.repo, revision=self.sha, version="8.2.0", name="tenants-api")
        for mutation in ("project", "dependencies", "failed", "artifact", "valid"):
            api = self.api()
            payload, digest = make_backfill_zip(
                archive, graph, repository=self.repo, sha=self.sha, version="8.2.0",
                project=PROJECT if mutation == "project" else self.project,
                resolvedDependencies={} if mutation == "dependencies" else self.pins,
                container={"name": "tenants-api", "path": backfill.ARCHIVE_MEMBER,
                           **{key: graph[key] for key in ("root", "platforms", "children")}})
            api.artifact_payload = payload
            api.responses[f"/repos/{self.repo}/actions/runs/99"] = {
                "id": 99, "path": backfill.WORKFLOW_PATH, "event": "workflow_dispatch",
                "head_branch": "main", "head_sha": HEAD_SHA, "status": "completed",
                "conclusion": "failure" if mutation == "failed" else "success"}
            api.responses[f"/repos/{self.repo}/actions/artifacts/88"] = {
                "id": 88, "expired": False, "digest": digest, "workflow_run": {"id": 99},
                "name": "other" if mutation == "artifact" else "hexalith-container-backfill"}
            publisher = Mock()

            def publish():
                return backfill.publish_backfill(
                    api, version="8.2.0", sha=self.sha, container_repository="tenants-api",
                    runtimes="linux-x64", artifact_id="88", artifact_run="99", artifact_digest=digest,
                    workflow_ref=f"{self.repo}/{backfill.WORKFLOW_PATH}@refs/heads/main",
                    head_sha=HEAD_SHA, username="u", password="p", publisher=publisher)
            with self.subTest(mutation=mutation):
                if mutation != "valid":
                    with self.assertRaises(ReleaseError):
                        publish()
                    publisher.assert_not_called()
                else:
                    outcome = publish()
                    publisher.assert_called_once()
                    self.assertTrue(publisher.call_args.kwargs["registry"].require_absent)
                    self.assertEqual(self.pins, outcome["resolvedDependencies"])
                    self.assertEqual(self.inventory, outcome["original"]["inventory"])
                    self.assertEqual(graph["root"], outcome["rootDigest"])


if __name__ == "__main__":
    unittest.main()
