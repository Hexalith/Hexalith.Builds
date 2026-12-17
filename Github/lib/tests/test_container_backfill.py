"""Unit tests for exact-source container backfill verification and publication."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
import unittest
import zipfile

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


def make_backfill_zip(tar_bytes: bytes, graph: dict) -> tuple[bytes, str]:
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


if __name__ == "__main__":
    unittest.main()
