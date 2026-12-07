"""Exercise draft creation against real Git histories and a local HTTP API."""
from __future__ import annotations

import copy
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest.mock import patch
import warnings
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import release_draft as draft
from release_state import Git, ReleaseError
sys.path.insert(0, str(Path(__file__).resolve().parent))
from actions_expressions import run_composite

REPOSITORY = "Example/ReleaseFixture"
VERSION = "2.3.5"
RUN = 123
ARTIFACT = 456
MCPCLI_PAIR = ("Hexalith.McpCli", "Hexalith.McpCli.Abstractions")


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def zip_bytes(files):
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, data in files:
            archive.writestr(name, data)
    return result.getvalue()


def package(sha, *, package_id="Fixture.Package", version=VERSION):
    return zip_bytes([(package_id + ".nuspec", '<package xmlns="http://schemas.microsoft.com/packaging/2013/05/nuspec.xsd">'
        '<metadata><id>' + package_id + '</id><version>' + version + '</version>'
        '<repository type="git" url="https://github.com/' + REPOSITORY + '" commit="' + sha + '"/>'
        '</metadata></package>'), ("lib/net11.0/Fixture.dll", b"original-payload")])


def artifact(sha, *, version=VERSION, packages=True, manifest=None, extra=(), nuspec=None):
    values = {"sha": sha, "version": version,
              "packages": [{"id": "Fixture.Package", "path": "packages/Fixture.Package." + version + ".nupkg"}] if packages else [],
              "containers": []}
    values = values if manifest is None else manifest
    files = [("release-manifest.json", json.dumps(values))]
    if packages:
        files.append(("packages/Fixture.Package." + version + ".nupkg", nuspec or package(sha, version=version)))
    return zip_bytes([*files, *extra])


def mcpcli_artifact(sha, *, package_ids=MCPCLI_PAIR, containers=()):
    manifest = {"sha": sha, "version": VERSION, "packages": [], "containers": []}
    files = []
    for package_id in package_ids:
        path = f"packages/{package_id}.{VERSION}.nupkg"
        manifest["packages"].append({"id": package_id, "path": path})
        files.append((path, package(sha, package_id=package_id)))
    for name, data in containers:
        path = f"containers/{len(manifest['containers'])}.tar"
        manifest["containers"].append({"name": name, "path": path})
        files.append((path, data))
    return artifact(sha, packages=False, manifest=manifest, extra=files)


def git_command(directory, *arguments):
    return subprocess.check_output(["git", "-C", str(directory), *arguments], stderr=subprocess.DEVNULL).decode().strip()


class History(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="release-draft-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        git_command(self.root, "init", "-b", "main")
        git_command(self.root, "config", "user.name", "Fixture")
        git_command(self.root, "config", "user.email", "fixture@example.invalid")
        (self.root / ".github/workflows").mkdir(parents=True)
        (self.root / ".github/workflows/release.yml").write_text("fixture\n")
        self.base = self.commit("feat: initial")
        git_command(self.root, "tag", "-a", "v2.3.4", "-m", "annotated base")
        self.sha = self.commit("fix: ship original payload")
        self.git = Git(self.root)
        self.payload = artifact(self.sha)

    def commit(self, message):
        git_command(self.root, "add", ".")
        git_command(self.root, "commit", "--allow-empty", "-m", message)
        return git_command(self.root, "rev-parse", "HEAD")

    def refresh(self, git, repository, sha):
        actual = git.run
        def run(*arguments, **keywords):
            if arguments[0] == "fetch":
                self.refresh_count += 1
                return None
            return actual(*arguments, **keywords)
        with patch.object(git, "run", side_effect=run):
            draft.refresh_workflows(git, repository, sha)

    def invoke(self, api, **changes):
        values = {"sha": self.sha, "version": VERSION, "artifact_id": ARTIFACT,
                  "digest": digest(self.payload), "run_id": RUN, "notes": "Release notes"}
        values.update(changes)
        self.refresh_count = 0
        self.emitted = []
        return draft.create_draft(self.git, api, refresh=self.refresh, emit=self.emitted.append, **values)


class DraftApiFixture:
    def __init__(self, sha, payload):
        self.repository, self.payload = REPOSITORY, payload
        self.metadata = {"id": ARTIFACT, "name": "release", "expired": False, "digest": digest(payload),
            "expires_at": (datetime.now(timezone.utc) + timedelta(days=90)).isoformat(),
            "workflow_run": {"id": RUN, "head_sha": sha}}
        self.drafts, self.writes, self.events = [], [], []
        self.response_change = lambda value: value
        self.clock = time.monotonic

    def get(self, path, deadline=None):
        self.events.append("metadata")
        return self.metadata

    def pages(self, path, deadline=None):
        self.events.append("relist")
        yield from self.drafts

    def artifact_bytes(self, artifact_id):
        self.events.append("download")
        return self.payload

    def post_draft(self, document):
        self.events.append("post")
        self.writes.append(copy.deepcopy(document))
        response = {**document, "id": 789, "author": {"login": "github-actions[bot]"}}
        self.drafts.append(response)
        return self.response_change(response)


class VersionCreationTests(History):
    def test_exact_successors_and_every_rejected_shape(self):
        for version in ("2.3.5", "2.4.0", "3.0.0"):
            with self.subTest(version=version):
                self.assertEqual(draft.strict_successor(self.git, self.sha, version), "v2.3.4")
        for version in ("2.3.6", "2.4.1", "3.1.0", "2.3.4", "1.9.9", "02.3.5", "2.03.5", "2.3.05",
                        "2.3.5-rc.1", "2.3.5+metadata", "v2.3.5", "2.3", "", "2.3.5\n"):
            with self.subTest(version=version), self.assertRaises(ReleaseError):
                draft.strict_successor(self.git, self.sha, version)

    def test_reachable_annotated_tag_wins_over_prerelease_and_unreachable(self):
        git_command(self.root, "tag", "v99.0.0-rc.1")
        git_command(self.root, "checkout", "--orphan", "other")
        self.commit("feat: unreachable")
        git_command(self.root, "tag", "v99.0.0")
        git_command(self.root, "checkout", "main")
        self.assertEqual(draft.strict_successor(self.git, self.sha, VERSION), "v2.3.4")

    def test_tagless_accepts_only_one_zero_zero(self):
        git_command(self.root, "tag", "-d", "v2.3.4")
        self.assertEqual(draft.strict_successor(self.git, self.sha, "1.0.0"), "")
        for version in ("0.1.0", "1.0.1", "2.0.0"):
            with self.subTest(version=version), self.assertRaises(ReleaseError):
                draft.strict_successor(self.git, self.sha, version)


class InventoryTests(History):
    def inventory(self, payload):
        return draft.artifact_inventory(payload, sha=self.sha, version=VERSION,
                                         digest=digest(payload), repository=REPOSITORY)

    def test_real_package_metadata_and_empty_payload(self):
        self.assertEqual(self.inventory(self.payload), {"packages": ["Fixture.Package"], "containers": []})
        self.assertEqual(self.inventory(artifact(self.sha, packages=False)), {"packages": [], "containers": []})

    def test_mcpcli_authentic_archive_requires_exact_pair_and_refuses_containers(self):
        import oci_archive as oci
        import test_release_oci as fixtures

        repository = "hexalith/hexalith.mcpcli"

        def inventory(payload, **outputs):
            return draft.artifact_inventory(payload, sha=self.sha, version=VERSION,
                                             digest=digest(payload), repository=repository, **outputs)

        self.assertEqual({"packages": list(MCPCLI_PAIR), "containers": []}, inventory(mcpcli_artifact(self.sha)))
        for selected in ((), MCPCLI_PAIR[:1], (*MCPCLI_PAIR, "Fixture.Third"), (MCPCLI_PAIR[0], "Fixture.Other")):
            with self.subTest(selected=selected):
                payload = mcpcli_artifact(self.sha, package_ids=selected)
                self.assertEqual(sorted(selected), self.inventory(payload)["packages"])
                files, paths, policies = {}, {}, {}
                with self.assertRaisesRegex(ReleaseError, "archive inventory must contain the approved package pair"):
                    inventory(payload, files=files, package_paths=paths, package_policies=policies)
                self.assertEqual(({}, {}, {}), (files, paths, policies))

        source, combined = self.root / "sdk.tar", self.root / "mcpcli.tar"
        with patch.object(fixtures, "SHA", self.sha), patch.object(fixtures, "REPOSITORY", repository):
            fixtures.sdk_archive(source, version=VERSION)
        oci.combine_archives([(source, {"os": "linux", "architecture": "amd64"})], combined,
                             revision=self.sha, version=VERSION, repository=repository, name="product/image")
        payload = mcpcli_artifact(self.sha, containers=[("product/image", combined.read_bytes())])
        with self.assertRaisesRegex(ReleaseError, "release inventory must not contain containers"):
            inventory(payload)

    def test_nested_nuspec_content_is_payload_but_root_nuspec_stays_unique(self):
        with zipfile.ZipFile(io.BytesIO(package(self.sha))) as archive:
            files = [(name, archive.read(name)) for name in archive.namelist()]
        nested = zip_bytes([*files, ("content/templates/template.nuspec", b"<package/>")])
        self.assertEqual(self.inventory(artifact(self.sha, nuspec=nested))["packages"], ["Fixture.Package"])
        second = zip_bytes([*files, ("Other.nuspec", files[0][1])])
        with self.assertRaisesRegex(ReleaseError, "one bounded root nuspec"):
            self.inventory(artifact(self.sha, nuspec=second))

    def test_nuspec_dtd_entities_rejected_for_utf8_and_utf16_encodings(self):
        with zipfile.ZipFile(io.BytesIO(package(self.sha))) as archive:
            xml = archive.read("Fixture.Package.nuspec").decode("utf-8")
        for encoding, declaration in (("utf-8", "UTF-8"), ("utf-16", "UTF-16"),
                                      ("utf-16-le", "UTF-16"), ("utf-16-be", "UTF-16")):
            header = '<?xml version="1.0" encoding="' + declaration + '"?>'
            valid = zip_bytes([("Fixture.Package.nuspec", (header + xml).encode(encoding))])
            with self.subTest(encoding=encoding, declaration=False):
                self.assertEqual(self.inventory(artifact(self.sha, nuspec=valid))["packages"], ["Fixture.Package"])
            poisoned = (header + '<!DOCTYPE package [<!ENTITY id "Fixture.Package">]>'
                        + xml.replace("<id>Fixture.Package</id>", "<id>&id;</id>"))
            malicious = zip_bytes([("Fixture.Package.nuspec", poisoned.encode(encoding))])
            with self.subTest(encoding=encoding, declaration=True), self.assertRaisesRegex(
                    ReleaseError, "package XML declarations are forbidden"):
                self.inventory(artifact(self.sha, nuspec=malicious))

    def test_tampered_digest_and_package_metadata(self):
        with self.assertRaisesRegex(ReleaseError, "digest"):
            draft.artifact_inventory(self.payload + b"tampered", sha=self.sha, version=VERSION,
                                       digest=digest(self.payload), repository=REPOSITORY)
        for change in ({"sha": "a" * 40}, {"package_id": "Other.Package"}, {"version": "9.9.9"}):
            with self.subTest(change=change), self.assertRaises(ReleaseError):
                self.inventory(artifact(self.sha, nuspec=package(**{"sha": self.sha, **change})))

    def test_unsafe_duplicate_and_unlisted_members(self):
        for name in ("../escaped", "/escaped", "packages/../../escaped", "packages\\escaped", "unlisted.txt"):
            with self.subTest(name=name), self.assertRaises(ReleaseError):
                self.inventory(artifact(self.sha, extra=[(name, b"data")]))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            repeated = artifact(self.sha, extra=[("release-manifest.json", "{}")])
        with self.assertRaises(ReleaseError):
            self.inventory(repeated)
        symlink = zipfile.ZipInfo("packages/link.nupkg")
        symlink.external_attr = (0o120777 << 16)
        with self.assertRaises(ReleaseError):
            self.inventory(zip_bytes([("release-manifest.json", "{}"), (symlink, "outside")]))

    def test_manifest_closed_identity_and_duplicate_json_rules(self):
        base = {"sha": self.sha, "version": VERSION, "packages": [], "containers": []}
        invalid = [{**base, "sha": "a" * 40}, {**base, "version": "9.9.9"}, {**base, "extra": "value"},
                   {**base, "packages": {}}, {**base, "containers": None},
                   {**base, "packages": [{"id": "Invalid,Id", "path": "packages/F.nupkg"}]},
                   {**base, "packages": [{"id": "A", "path": "../F.nupkg"}]},
                   {**base, "packages": [{"id": "A", "path": "packages/missing.nupkg"}]}]
        for manifest in invalid:
            with self.subTest(manifest=manifest), self.assertRaises(ReleaseError):
                self.inventory(artifact(self.sha, packages=False, manifest=manifest))
        duplicate = '{"sha":"' + self.sha + '","sha":"' + self.sha + '","version":"' + VERSION + '","packages":[],"containers":[]}'
        with self.assertRaises(ReleaseError):
            self.inventory(zip_bytes([("release-manifest.json", duplicate)]))

    def test_size_caps_are_enforced_before_reading_members(self):
        with patch.object(draft, "MAX_ARCHIVE", 10), self.assertRaises(ReleaseError):
            self.inventory(self.payload)
        with patch.object(draft, "MAX_MANIFEST", 10), self.assertRaises(ReleaseError):
            self.inventory(self.payload)

    def test_authenticated_container_inventory_runs_production_oci_graph_validation(self):
        import oci_archive as oci
        import test_release_oci as fixtures
        source, combined = self.root / "sdk.tar", self.root / "original.tar"
        with patch.object(fixtures, "SHA", self.sha), patch.object(fixtures, "REPOSITORY", REPOSITORY):
            fixtures.sdk_archive(source, version=VERSION)
        oci.combine_archives([(source, {"os": "linux", "architecture": "amd64"})], combined,
                             revision=self.sha, version=VERSION, repository=REPOSITORY, name="product/image")
        manifest = {"sha": self.sha, "version": VERSION, "packages": [],
                    "containers": [{"name": "product/image", "path": "containers/image.tar"}]}
        payload = artifact(self.sha, packages=False, manifest=manifest,
                           extra=[("containers/image.tar", combined.read_bytes())])
        self.assertEqual(self.inventory(payload), {"packages": [], "containers": ["product/image"]})
        manifest["containers"][0]["name"] = "other/image"
        payload = artifact(self.sha, packages=False, manifest=manifest,
                           extra=[("containers/image.tar", combined.read_bytes())])
        with self.assertRaisesRegex(ReleaseError, "container identity/graph"):
            self.inventory(payload)

    def test_duplicate_package_ids_and_paths_are_rejected(self):
        for second_id, second_path in (("fixture.package", "packages/second.nupkg"),
                                       ("Other.Package", "packages/Fixture.Package.2.3.5.nupkg")):
            manifest = {"sha": self.sha, "version": VERSION, "containers": [], "packages": [
                {"id": "Fixture.Package", "path": "packages/Fixture.Package.2.3.5.nupkg"},
                {"id": second_id, "path": second_path}]}
            extras = [] if second_path.endswith("2.3.5.nupkg") else [(second_path, package(self.sha))]
            with self.subTest(second_id=second_id), self.assertRaises(ReleaseError):
                self.inventory(artifact(self.sha, manifest=manifest, extra=extras))


class DraftCreationTests(History):
    def api(self):
        return DraftApiFixture(self.sha, self.payload)

    def test_create_has_five_trailers_and_exact_eight_outputs_then_retry_reuses(self):
        api = self.api()
        api.drafts.append({"id": 12, "draft": True, "author": {"login": "human"}, "body": "untouched"})
        result = self.invoke(api)
        self.assertEqual(api.events, ["metadata", "download", "relist", "post"])
        self.assertEqual(self.refresh_count, 1)
        self.assertEqual(set(result), {"publish", "version", "sha", "last-tag", "draft-id", "artifact-id", "artifact-digest", "artifact-run"})
        self.assertEqual(result["publish"], "true")
        self.assertEqual(result["artifact-digest"], digest(self.payload))
        self.assertEqual(result["last-tag"], "v2.3.4")
        body = api.writes[0]["body"]
        self.assertNotIn("Live runtime qualification", body)
        self.assertEqual(len(draft.RESERVED.findall(body)), 5)
        self.assertIn("hexalith-release-packages: Fixture.Package\n", body)
        self.assertIn("hexalith-release-containers: \n", body)
        self.assertEqual(api.writes[0]["target_commitish"], self.sha)
        self.assertTrue(api.writes[0]["draft"])
        self.assertEqual(git_command(self.root, "tag", "--list", "v2.3.5"), "")
        self.assertEqual(self.invoke(api), result)
        self.assertEqual(len(api.writes), 1)
        self.assertEqual(api.drafts[0]["body"], "untouched")

    def test_builds_draft_discloses_live_status_and_preserves_a_preexisting_body(self):
        api = self.api()
        api.repository = draft.BUILDS_REPOSITORY
        self.invoke(api)
        body = api.writes[0]["body"]
        self.assertIn("Live runtime qualification", body)
        self.assertIn(f"/blob/{self.sha}/Props/Directory.Packages.props", body)
        self.assertEqual(5, len(draft.RESERVED.findall(body)))
        historical = "Earlier notes\n\n" + body[body.index("hexalith-release:"):]
        api.drafts[0]["body"] = historical
        self.invoke(api)
        self.assertEqual(1, len(api.writes))
        self.assertEqual(historical, api.drafts[0]["body"])

    def test_mcpcli_draft_rejects_missing_empty_or_reserved_migration_status(self):
        status = self.root / "docs/release/migration-status.md"
        status.parent.mkdir(parents=True)
        for text, error in ((None, r"cannot read docs/release/migration-status\.md"),
                            ("\n", r"migration-status\.md is empty"),
                            ("Status\nhexalith-release-run: 999\n", "reserved release trailer")):
            with self.subTest(text=text):
                if text is not None:
                    status.write_text(text, encoding="utf-8")
                    self.sha = self.commit("docs: update migration status")
                self.payload = mcpcli_artifact(self.sha)
                api = self.api()
                api.repository = "Hexalith/Hexalith.McpCli"
                with self.assertRaisesRegex(ReleaseError, error):
                    self.invoke(api)
                self.assertEqual([], api.writes)
                self.assertEqual([], self.emitted)

    def test_mcpcli_draft_requires_the_frozen_suffix_on_create_and_retry(self):
        status = self.root / "docs/release/migration-status.md"
        status.parent.mkdir(parents=True)
        status.write_text("## Migration status\n\nRetirement gates remain open.\n", encoding="utf-8")
        self.sha = self.commit("fix: record migration status")
        self.payload = mcpcli_artifact(self.sha)
        api = self.api()
        api.repository = "hexalith/hexalith.mcpcli"

        def omit_status(document):
            document["body"] = document["body"].split("\n\n## Migration status", 1)[0]
            return document

        api.response_change = omit_status
        for attempt in ("create", "retry"):
            with self.subTest(attempt=attempt):
                with self.assertRaisesRegex(ReleaseError, "draft body differs from the frozen migration status"):
                    self.invoke(api)
                self.assertEqual(1, len(api.writes))
                self.assertEqual([], self.emitted)

    def test_artifact_identity_failures_never_write(self):
        for change in ({"id": 1}, {"name": "other"}, {"expired": True}, {"digest": "sha256:" + "0" * 64},
                       {"workflow_run": {"id": 1, "head_sha": self.sha}},
                       {"workflow_run": {"id": RUN, "head_sha": "a" * 40}},
                       {"expires_at": "2020-01-01T00:00:00Z"}, {"expires_at": None}):
            api = self.api()
            api.metadata.update(change)
            with self.subTest(change=change), self.assertRaises(ReleaseError):
                self.invoke(api)
            self.assertEqual(api.writes, [])

    def test_invalid_versions_notes_or_payload_never_write(self):
        for changes in ({"version": "2.4.1"}, {"notes": "Notes\nhexalith-release-run: 999"},
                        {"notes": "Notes\n  HEXALITH-RELEASE: poison"},
                        {"notes": "Notes\rhexalith-release: poison"}, {"digest": "bad"}):
            api = self.api()
            with self.subTest(changes=changes), self.assertRaises(ReleaseError):
                self.invoke(api, **changes)
            self.assertEqual(api.writes, [])
        api = self.api()
        api.payload += b"tamper"
        with self.assertRaises(ReleaseError):
            self.invoke(api)
        self.assertEqual(api.writes, [])

    def test_competing_and_conflicting_same_run_drafts_never_write_again(self):
        for marker, replacement in (("hexalith-release-run: 123", "hexalith-release-run: 999"),
                                    ("hexalith-release-packages: Fixture.Package", "hexalith-release-packages: Other.Package"),
                                    ("hexalith-release-artifact: 456", "hexalith-release-artifact: 999")):
            api = self.api()
            self.invoke(api)
            api.drafts[0]["body"] = api.drafts[0]["body"].replace(marker, replacement)
            with self.subTest(marker=marker), self.assertRaises(ReleaseError):
                self.invoke(api)
            self.assertEqual(len(api.writes), 1)

    def test_invalid_bot_marker_and_multiple_marked_drafts_block_creation(self):
        api = self.api()
        self.invoke(api)
        api.drafts[0]["target_commitish"] = "a" * 40
        with self.assertRaises(ReleaseError):
            self.invoke(api)
        self.assertEqual(len(api.writes), 1)
        api = self.api()
        self.invoke(api)
        api.drafts.append({**api.drafts[0], "id": 790})
        with self.assertRaises(ReleaseError):
            self.invoke(api)
        self.assertEqual(len(api.writes), 1)

    def test_complete_workflow_tree_race_blocks_api_write(self):
        api = self.api()
        (self.root / ".github/workflows/unrelated.yml").write_text("new workflow\n")
        self.commit("ci: change another workflow")
        with self.assertRaisesRegex(ReleaseError, "workflows changed on main during the release, nothing released"):
            self.invoke(api)
        self.assertEqual(api.writes, [])
        self.assertEqual(self.emitted, [])

    def test_main_product_change_preserves_frozen_source_and_allows_creation(self):
        api = self.api()
        (self.root / "product.txt").write_text("new product change\n")
        self.commit("fix: product change during build")
        self.assertEqual(self.invoke(api)["sha"], self.sha)
        self.assertEqual(api.writes[0]["target_commitish"], self.sha)

    def test_fresh_fetch_force_rewrite_with_identical_workflows_blocks_post_and_handoff(self):
        api = self.api()
        unrelated = git_command(self.root, "commit-tree", self.sha + "^{tree}", "-m", "unrelated same tree")
        git_command(self.root, "update-ref", "refs/heads/rewritten", unrelated)
        temporary = tempfile.TemporaryDirectory(prefix="release-draft-force-rewrite-")
        self.addCleanup(temporary.cleanup)
        remote, frozen = Path(temporary.name) / "remote.git", Path(temporary.name) / "frozen.git"
        git_command(self.root, "clone", "--bare", str(self.root), str(remote))
        git_command(self.root, "clone", "--bare", str(self.root), str(frozen))
        fetches = []
        class FetchRemote(Git):
            def run(inner, *arguments, **keywords):
                if arguments[0] == "fetch":
                    # Rewrite the remote only when the production fresh-main fetch starts.
                    git_command(remote, "update-ref", "refs/heads/main", unrelated, self.sha)
                    fetches.append(arguments)
                    arguments = ("-c", "protocol.file.allow=always", *(
                        str(remote) if value == "https://github.com/" + REPOSITORY + ".git" else value
                        for value in arguments))
                return super().run(*arguments, **keywords)
        git = FetchRemote(frozen)
        self.assertTrue(git.ancestor(self.sha, "refs/heads/main"))
        self.assertEqual(git.run("ls-tree", "-z", self.sha, "--", ".github/workflows").stdout,
                         git.run("ls-tree", "-z", unrelated, "--", ".github/workflows").stdout)
        emitted = []
        with self.assertRaisesRegex(ReleaseError, "release source is no longer an ancestor of main"):
            draft.create_draft(git, api, sha=self.sha, version=VERSION, artifact_id=ARTIFACT,
                               digest=digest(self.payload), run_id=RUN, notes="Release notes", emit=emitted.append)
        self.assertEqual(len(fetches), 1)
        self.assertEqual(git.run("rev-parse", "refs/heads/main").stdout.decode().strip(), unrelated)
        self.assertFalse(git.ancestor(self.sha, "refs/heads/main"))
        self.assertEqual(api.writes, [])
        self.assertEqual(emitted, [])

    def test_returned_draft_must_validate_before_outputs(self):
        for change in (lambda value: {**value, "author": {"login": "other"}}, lambda _value: [],
                       lambda value: {**value, "draft": False},
                       lambda value: {**value, "body": value["body"] + "hexalith-release-run: 123\n"}):
            api = self.api()
            api.response_change = change
            with self.subTest(change=change), self.assertRaises(ReleaseError):
                self.invoke(api)
            self.assertEqual(self.emitted, [])

    def test_empty_inventory_persists_empty_list_trailers(self):
        self.payload = artifact(self.sha, packages=False)
        api = self.api()
        self.invoke(api)
        self.assertIn("hexalith-release-packages: \nhexalith-release-containers: \n", api.writes[0]["body"])


@contextmanager
def http_fixture(control, *, tls=None):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_arguments):
            pass
        def send_json(self, status, document):
            encoded = json.dumps(document).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
        def do_GET(self):
            control.requests.append(("GET", self.path, self.headers.get("Authorization")))
            if self.path.endswith("/zip"):
                self.send_response(302)
                self.send_header("Location", control.location)
                self.end_headers()
            elif self.path == "/archive":
                self.send_response(200)
                self.send_header("Content-Length", str(len(control.payload)))
                self.end_headers()
                self.wfile.write(control.payload)
            elif "/actions/artifacts/" in self.path:
                self.send_json(200, control.metadata)
            elif "/releases?" in self.path:
                self.send_json(200, control.drafts)
            elif "/releases/" in self.path:
                release = next((value for value in control.drafts
                                if str(value["id"]) == self.path.rsplit("/", 1)[-1]), None)
                self.send_json(200 if release is not None else 404, release or {})
            else:
                self.send_json(404, {})
        def do_POST(self):
            control.requests.append(("POST", self.path, self.headers.get("Authorization")))
            if control.post_status != 201:
                self.send_json(control.post_status, {"message": "secret transport details suppressed"})
                return
            document = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_json(201, control.post_draft(document))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    if tls is not None:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield ("https" if tls is not None else "http") + "://127.0.0.1:" + str(server.server_port)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class HttpDraftTests(History):
    def test_executed_metadata_signed_download_and_post_are_credential_separated(self):
        control = DraftApiFixture(self.sha, self.payload)
        control.requests, control.location, control.post_status = [], "https://signed.example.invalid/archive", 201
        notes = ("## [2.3.5](https://github.com/Example/ReleaseFixture/compare/v2.3.4...v2.3.5) (2026-11-11)\n\n"
                 "### Bug Fixes\n\n* preserve generated multiline notes ([abc1234](https://example.invalid/abc1234))\n\n"
                 "### Performance Improvements\n\n* keep internal blank lines and punctuation: a:b\n")
        with http_fixture(control) as base:
            api = draft.DraftApi(REPOSITORY, "test-token", base)
            actual_opener = urllib.request.build_opener(draft.NoRedirect())
            class SignedTransport:
                def open(self, url, timeout):
                    self_url = url
                    if self_url != control.location:
                        raise AssertionError("unexpected signed destination")
                    return actual_opener.open(base + "/archive", timeout=timeout)
            with patch.object(urllib.request, "build_opener", return_value=SignedTransport()):
                result = self.invoke(api, notes=notes)
            persisted = api.get(f"/repos/{REPOSITORY}/releases/{result['draft-id']}", deadline=time.monotonic() + 2)
        self.assertEqual(result["draft-id"], "789")
        prefix, boundary, trailers = persisted["body"].partition("\n\nhexalith-release:")
        self.assertEqual(prefix, notes.rstrip())
        self.assertEqual(boundary, "\n\nhexalith-release:")
        self.assertEqual("hexalith-release:" + trailers, "\n".join([
            "hexalith-release: " + self.sha, "hexalith-release-run: " + str(RUN),
            f"hexalith-release-artifact: {ARTIFACT} {digest(self.payload)}",
            "hexalith-release-packages: Fixture.Package", "hexalith-release-containers: ", ""]))
        self.assertEqual(len(draft.RESERVED.findall(persisted["body"])), 5)
        self.assertEqual([entry[0] for entry in control.requests], ["GET", "GET", "GET", "GET", "POST", "GET"])
        self.assertIsNone(next(entry[2] for entry in control.requests if entry[1] == "/archive"))
        self.assertTrue(all(entry[2] == "Bearer test-token" for entry in control.requests if entry[1] != "/archive"))

    def test_insecure_artifact_redirect_and_http_errors_fail_closed(self):
        control = DraftApiFixture(self.sha, self.payload)
        control.requests, control.location, control.post_status = [], "http://example.invalid/archive", 201
        with http_fixture(control) as base:
            api = draft.DraftApi(REPOSITORY, "test-token", base)
            with self.assertRaisesRegex(ReleaseError, "HTTPS"):
                self.invoke(api)
            self.assertFalse(any(entry[0] == "POST" for entry in control.requests))
            control.post_status = 403
            with self.assertRaisesRegex(ReleaseError, "HTTP 403") as error:
                api.post_draft({"draft": True})
            self.assertNotIn("secret", str(error.exception))

    def test_api_json_reads_and_writes_are_capped_and_redirects_are_not_followed(self):
        control = DraftApiFixture(self.sha, self.payload)
        control.requests, control.location, control.post_status = [], "https://example.invalid/archive", 201
        with http_fixture(control) as base:
            api = draft.DraftApi(REPOSITORY, "test-token", base)
            with patch.object(draft, "MAX_JSON", 10), self.assertRaises(ReleaseError):
                api.get(f"/repos/{REPOSITORY}/actions/artifacts/{ARTIFACT}", deadline=time.monotonic() + 2)
            with patch.object(draft, "MAX_JSON", 10), self.assertRaises(ReleaseError):
                api.post_draft({"draft": True})
            control.post_status = 302
            previous = len(control.requests)
            with self.assertRaisesRegex(ReleaseError, "HTTP 302"):
                api.post_draft({"draft": True})
            self.assertEqual(len(control.requests), previous + 1)
            with self.assertRaisesRegex(ReleaseError, "HTTP 404"):
                api.get(f"/repos/{REPOSITORY}/missing", deadline=time.monotonic() + 2)

    def test_network_deadline_bounds_dribbling_and_size_controls(self):
        with self.assertRaisesRegex(ReleaseError, "deadline"):
            draft.bounded(lambda: time.sleep(0.2), deadline=time.monotonic() + 0.02)
        response = io.BytesIO(b"01234567890")
        response.headers = {}
        with self.assertRaisesRegex(ReleaseError, "size limit"):
            draft.limited_read(response, 10)
        for length, message in (("11", "size limit"), ("-1", "size limit"), ("eleven", "invalid release response length")):
            with self.subTest(length=length):
                response = io.BytesIO(b"0123456789")
                response.headers = {"Content-Length": length}
                with self.assertRaisesRegex(ReleaseError, message):
                    draft.limited_read(response, 10)


class DraftCompositeTests(History):
    def test_subprocess_action_uses_only_trusted_python_git_api_and_never_checks_out(self):
        """Execute the action's real run command with anonymous real Git and TLS data."""
        actual_git = shutil.which("git")
        actual_openssl = shutil.which("openssl")
        self.assertIsNotNone(actual_openssl)
        (self.root / ".gitattributes").write_text("*.json filter=poison\n")
        self.sha = self.commit("ci: add poisoned checkout filter")
        self.payload = artifact(self.sha)
        control = DraftApiFixture(self.sha, self.payload)
        control.requests, control.location, control.post_status = [], "", 201
        work = self.root / "adapter"
        work.mkdir()
        certificate, key = work / "certificate.pem", work / "key.pem"
        subprocess.run([actual_openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(certificate), "-days", "1", "-subj", "/CN=127.0.0.1",
            "-addext", "subjectAltName=IP:127.0.0.1"], check=True, capture_output=True)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(certificate, key)
        commands = work / "commands.jsonl"
        binaries = work / "bin"
        binaries.mkdir()
        wrapper = binaries / "git"
        wrapper.write_text(f'''#!{sys.executable}
import json, os, subprocess, sys
assert not any(k in os.environ for k in ('GITHUB_TOKEN', 'GH_TOKEN', 'GITHUB_SHA'))
arguments = sys.argv[1:]
with open(os.environ['TEST_GIT_LEDGER'], 'a') as stream:
    stream.write(json.dumps(arguments) + '\\n')
if 'fetch' in arguments:
    arguments = [os.environ['TEST_REMOTE'] if argument.startswith('https://github.com/') else argument
                 for argument in arguments]
    arguments = [argument.replace('protocol.file.allow=never', 'protocol.file.allow=always')
                 for argument in arguments]
raise SystemExit(subprocess.call([{actual_git!r}, *arguments]))
''')
        wrapper.chmod(0o755)
        for tool in ("dotnet", "npm", "uv", "pip"):
            executable = binaries / tool
            executable.write_text("#!/bin/sh\necho forbidden-tool >&2\nexit 99\n")
            executable.chmod(0o755)
        action_path = Path(__file__).resolve().parents[2] / "release-draft"
        # Execute the composite's own input/env/output mappings; RELEASE_* is never preset.
        output = work / "output"
        output.write_text("")
        environment = {**os.environ, "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
            "GITHUB_ACTION_PATH": str(action_path), "GITHUB_TOKEN": "adapter-secret-marker",
            "GITHUB_REPOSITORY": REPOSITORY, "GITHUB_RUN_ID": str(RUN), "GITHUB_OUTPUT": str(output),
            "TEST_REMOTE": str(self.root), "TEST_GIT_LEDGER": str(commands), "SSL_CERT_FILE": str(certificate)}
        for name in ("RELEASE_SHA", "RELEASE_VERSION", "RELEASE_NOTES", "RELEASE_ARTIFACT_ID", "RELEASE_ARTIFACT_DIGEST"):
            environment.pop(name, None)
        notes = "## Subprocess notes\n\n* multiline entry"
        inputs = {"sha": self.sha, "version": VERSION, "notes": notes, "artifact-id": str(ARTIFACT),
                  "artifact-digest": digest(self.payload)}
        with http_fixture(control, tls=tls) as signed_base, http_fixture(control) as base:
            control.location = signed_base + "/archive"
            environment["GITHUB_API_URL"] = base
            values, processes = run_composite(action_path, inputs, environment, cwd=work, runner_temp=work)
        result = processes[-1]
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(values["publish"], "true")
        self.assertEqual(values["sha"], self.sha)
        self.assertEqual(values["artifact-run"], str(RUN))
        self.assertEqual(values["artifact-digest"], digest(self.payload))
        self.assertEqual(len(values), 12)
        self.assertEqual({key: values[key] for key in ("artifact-attempt", "companion-id", "companion-digest")},
                         {"artifact-attempt": "", "companion-id": "", "companion-digest": ""})
        self.assertEqual(values["noop-reason"], "")
        self.assertNotIn("adapter-secret-marker", result.stdout + result.stderr + commands.read_text())
        self.assertNotIn("forbidden-tool", result.stdout + result.stderr)
        invocations = [json.loads(line) for line in commands.read_text().splitlines()]
        self.assertEqual(sum("fetch" in arguments for arguments in invocations), 2)
        self.assertFalse(any("checkout" in arguments or "submodule" in arguments for arguments in invocations))
        self.assertEqual(len(control.writes), 1)
        self.assertTrue(control.writes[0]["body"].startswith(notes + "\n\nhexalith-release: " + self.sha + "\n"))
        self.assertIsNone(next(entry[2] for entry in control.requests if entry[1] == "/archive"))
        self.assertEqual(git_command(self.root, "tag", "--list", "v2.3.5"), "")


class MemoriesPairTests(unittest.TestCase):
    sha = "a" * 40
    now = datetime(2026, 12, 4, 18, tzinfo=timezone.utc)

    def setUp(self):
        import memories_release as memories
        import test_release_oci as oci
        from oci_archive import combine_archives
        self.memories = memories
        packages = {f"Hexalith.Memories.Fixture{i}": f"src/Package{i}/Package{i}.csproj" for i in range(10)}
        images = {name: f"src/Image{i}/Image{i}.csproj" for i, name in enumerate(sorted(memories.IMAGES))}
        self.git = type("PinnedGit", (), {"run": lambda _, *args: type("Output", (), {
            "stdout": memories.RENDER_INPUTS[args[-1].split(":", 1)[1]].encode() + b"\n"})(),
            "blob": lambda _, _sha, path: json.dumps({"packages": [{"id": key, "project": project}
                for key, project in packages.items()]} if path.endswith("packages.json") else {
                "schemaVersion": "hexalith.memories.container-publication.v1", "platforms": memories.PLATFORMS,
                "images": [{"repository": key, "project": project} for key, project in images.items()]}).encode()})()
        entries = []
        manifest = {"sha": self.sha, "version": VERSION, "packages": [], "containers": []}
        for name in packages:
            path = f"packages/{name}.{VERSION}.nupkg"
            entries.append((path, package(self.sha, package_id=name)))
            manifest["packages"].append({"id": name, "path": path})
        with tempfile.TemporaryDirectory() as temporary, patch.object(oci, "SHA", self.sha), patch.object(oci, "REPOSITORY", memories.REPOSITORY):
            sources = []
            for arch in ("amd64", "arm64"):
                path = Path(temporary) / f"{arch}.tar"
                oci.sdk_archive(path, arch, version=VERSION)
                sources.append((path, {"os": "linux", "architecture": arch}))
            for name in images:
                path = Path(temporary) / f"{name}.tar"
                combine_archives(sources, path, revision=self.sha, version=VERSION, repository=memories.REPOSITORY, name=name)
                member = f"containers/{path.name}"
                entries.append((member, path.read_bytes()))
                manifest["containers"].append({"name": name, "path": member})
        self.entries, self.manifest = entries, manifest
        primary = zip_bytes([("release-manifest.json", json.dumps(manifest)), *entries])
        normalized = b"".join(f"kind: Deployment\n        image: {image}\n---\n".encode()
                              for image in memories.image_arguments("0.0.0").values())
        self.deployment = normalized.replace(b":0.0.0\n", b":" + VERSION.encode() + b"\n")
        companion = zip_bytes([(memories.DEPLOYMENT, self.deployment)])
        render_pin = patch.object(memories, "RENDER_SHA256", hashlib.sha256(normalized).hexdigest())
        render_pin.start()
        self.addCleanup(render_pin.stop)
        self.workflow = memories.REHEARSAL_WORKFLOW
        self.values = {"sha": self.sha, "version": VERSION, "artifact-run": "123", "artifact-attempt": "2",
                       "artifact-id": "456", "artifact-digest": digest(primary), "companion-id": "457",
                       "companion-digest": digest(companion)}
        repo = {"id": 71, "full_name": memories.REPOSITORY}
        self.run = {"id": 123, "run_attempt": 2, "workflow_id": 34, "path": self.workflow,
                    "status": "in_progress", "conclusion": None, "event": "workflow_dispatch",
                    "repository": repo, "head_repository": repo, "head_branch": "main", "head_sha": self.sha,
                    "run_started_at": "2026-12-04T16:00:00Z", "updated_at": "2026-12-04T17:00:00Z"}
        self.data = {"": repo, "/actions/workflows/release-handoff-rehearsal.yml": {"id": 34},
                     "/actions/runs/123/attempts/2": self.run}
        self.payloads, self.read = {}, []
        self.artifact(456, 0, primary)
        self.artifact(457, 1, companion)
        test = self
        class Api:
            repository = memories.REPOSITORY
            clock = staticmethod(time.monotonic)
            def get(self, path, **_):
                return test.data.get(path.removeprefix("/repos/" + self.repository))
            def artifact_bytes(self, identity, **_):
                test.read.append(identity)
                return test.payloads[identity]
        self.api = Api()

    def artifact(self, identity, kind, payload):
        self.payloads[identity] = payload
        self.data[f"/actions/artifacts/{identity}"] = {
            "id": identity, "name": self.memories.artifact_names("2")[kind], "digest": digest(payload), "expired": False,
            "created_at": "2026-12-04T16:10:00Z", "expires_at": "2026-12-05T16:10:00Z",
            "workflow_run": {"id": 123, "head_sha": self.sha, "head_branch": "main", "repository_id": 71,
                             "head_repository_id": 71}}
        return self.data[f"/actions/artifacts/{identity}"]

    def verify(self, files, **kwargs):
        return self.memories.verify_pair(self.git, self.api, kwargs.pop("values", self.values),
            workflow=self.workflow, run_id="123", run_attempt="2", files=files, now=self.now, **kwargs)

    def test_exact_pair_exposes_original_bytes_only(self):
        files = {}
        inventory = self.verify(files)
        self.assertEqual((len(inventory["packages"]), len(inventory["containers"])), (10, 5))
        self.assertEqual(files, {**dict(self.entries), self.memories.DEPLOYMENT: self.deployment})

    def test_wrong_run_attempt_digest_expiry_and_missing_companion_refuse_before_download(self):
        for key, value in (("artifact-run", "999"), ("artifact-attempt", "1"),
                           ("companion-digest", "sha256:" + "0" * 64), ("companion-id", "999")):
            with self.subTest(key=key), self.assertRaises(ReleaseError):
                self.verify({}, values={**self.values, key: value})
        metadata = self.data["/actions/artifacts/457"]
        for target, key, value in ((metadata, "expired", True), (metadata, "created_at", "2026-12-04T14:00:00Z"),
                                   (metadata["workflow_run"], "head_repository_id", 72),
                                   (metadata["workflow_run"], "id", 999), (self.run, "workflow_id", 35)):
            with self.subTest(key=key), patch.dict(target, {key: value}), self.assertRaises(ReleaseError):
                self.verify({})
        self.assertEqual(self.read, [])

    def test_raw_digest_invalid_member_and_swapped_images_never_expose_original_files(self):
        original = self.payloads[457]
        for members in ([(self.memories.DEPLOYMENT, self.deployment), ("extra", b"extra")],
                        [("../" + self.memories.DEPLOYMENT, self.deployment)],
                        [(self.memories.DEPLOYMENT, self.deployment.replace(b"memories-mcp:", b"memories:", 1))],
                        [(self.memories.DEPLOYMENT, self.deployment + b"---\nkind: Secret\n")]):
            with self.subTest(members=[name for name, _ in members]):
                files = {}
                data = zip_bytes(members)
                self.artifact(457, 1, data)
                with self.assertRaises(ReleaseError):
                    self.verify(files, values={**self.values, "companion-digest": digest(data)})
                self.assertEqual(files, {})
        self.artifact(457, 1, original)
        for identity in (456, 457):
            with self.subTest(identity=identity), patch.dict(self.payloads, {identity: self.payloads[identity] + b"x"}):
                files = {}
                with self.assertRaisesRegex(ReleaseError, "digest mismatch"):
                    self.verify(files)
                self.assertEqual(files, {})

    def test_failed_attempt_receipt_binds_both_original_artifacts_before_replay(self):
        receipt = self.memories.receipt_bytes(self.values, self.workflow)
        def upload(data):
            archive = zip_bytes([(self.memories.RECEIPT, data)])
            self.artifact(458, 2, archive)
            return "458", digest(archive)
        receipt_identity = upload(receipt)
        with self.assertRaisesRegex(ReleaseError, "completed failed"):
            self.verify({}, receipt=receipt_identity)
        self.run.update(status="completed", conclusion="failure")
        files = {}
        self.verify(files, receipt=receipt_identity)
        self.assertEqual(files, {**dict(self.entries), self.memories.DEPLOYMENT: self.deployment})
        self.assertEqual(self.read, [458, 457, 456])
        for key in ("artifact-digest", "companion-digest"):
            with self.subTest(key=key), self.assertRaisesRegex(ReleaseError, "does not bind"):
                self.verify({}, receipt=upload(self.memories.receipt_bytes({**self.values, key: "sha256:" + "0" * 64}, self.workflow)))
        self.assertEqual(self.read, [458, 457, 456, 458, 458])

    def test_rehearsal_executes_both_specific_refusals_with_read_only_guards(self):
        from release_publish import rehearse
        m = self.memories
        self.git.ancestor = lambda sha, ref: sha == self.sha and ref == "refs/heads/main"
        environment = {"RELEASE_PUBLISH": "false", "GITHUB_SHA": self.sha,
            "GITHUB_WORKFLOW_REF": m.REPOSITORY + "/" + m.REHEARSAL_WORKFLOW + "@refs/heads/main",
            "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "2", "RELEASE_REHEARSAL_NEGATIVE": "both",
            "REGISTRY_READ_USERNAME": "reader", "REGISTRY_READ_PASSWORD": "read-only"}
        verify = m.verify_pair
        with (patch.object(m, "verify_pair", side_effect=lambda *a, **k: verify(*a, **k, now=self.now)),
              patch.object(m, "prove_current_source") as source, patch.object(m, "production_protection") as approval,
              patch.object(m, "destination_preflight") as destinations):
            result = rehearse(self.git, self.api, self.values, environment)
            self.assertEqual(result, {"verified-pair": "true", "refusal": "both", "replayed": "false",
                                      "package-count": "10", "container-count": "5"})
            for guard in (source, approval, destinations):
                guard.assert_called_once()
            self.assertEqual(self.read, [457, 456])
            for key, value in (("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "present"), ("REGISTRY_PASSWORD", "present"),
                               ("RELEASE_PUBLISH", "true")):
                with self.subTest(key=key), self.assertRaisesRegex(ReleaseError, "without publish credentials"):
                    rehearse(self.git, self.api, self.values, {**environment, key: value})
            self.assertEqual(self.read, [457, 456])

    def test_rehearsal_replays_the_failed_pair_only_in_a_separate_dispatch(self):
        from release_publish import rehearse
        m = self.memories
        self.git.ancestor = lambda sha, ref: sha == self.sha and ref == "refs/heads/main"
        self.run.update(status="completed", conclusion="failure")
        original_receipt = zip_bytes([(m.RECEIPT, m.receipt_bytes(self.values, self.workflow))])
        self.artifact(458, 2, original_receipt)
        values = {**self.values, "receipt-id": "458", "receipt-digest": digest(original_receipt)}
        environment = {"RELEASE_PUBLISH": "false", "GITHUB_SHA": "b" * 40,
            "GITHUB_WORKFLOW_REF": m.REPOSITORY + "/" + m.REHEARSAL_WORKFLOW + "@refs/heads/main",
            "GITHUB_RUN_ID": "124", "GITHUB_RUN_ATTEMPT": "1"}
        verify = m.verify_pair
        with (patch.object(m, "verify_pair", side_effect=lambda *a, **k: verify(*a, **k, now=self.now)),
              patch.object(m, "prove_current_source") as source, patch.object(m, "production_protection") as approval,
              patch.object(m, "destination_preflight") as destinations):
            with self.assertRaisesRegex(ReleaseError, "separate dispatch"):
                rehearse(self.git, self.api, values, {**environment, "GITHUB_RUN_ID": "123"})
            self.assertEqual(self.read, [])
            self.assertEqual(rehearse(self.git, self.api, values, environment), {
                "verified-pair": "true", "refusal": "", "replayed": "true", "package-count": "10", "container-count": "5"})
            self.assertEqual(self.read, [458, 457, 456])
            source.assert_called_once_with(self.api, "b" * 40, original_sha=self.sha)
            approval.assert_called_once_with(self.api)
            destinations.assert_not_called()

    def test_existing_deployment_asset_read_only_preflight_rejects_conflict_and_reuses_original(self):
        from release_publish import deployment_asset
        values = {**self.values, "draft-id": "55"}
        asset = {"id": 88, "name": self.memories.DEPLOYMENT, "state": "uploaded",
                 "size": len(self.deployment), "digest": digest(self.deployment)}
        self.api.upload_publication = lambda *_a, **_k: self.fail("unexpected GitHub deployment asset write")
        self.api.publication_bytes = lambda *_a, **_k: self.deployment
        self.api.pages = lambda *_a, **_k: [asset]
        deployment_asset(self.api, values, self.deployment)
        deployment_asset(self.api, values, self.deployment, upload=True)
        with patch.dict(asset, {"digest": "sha256:" + "0" * 64}), self.assertRaisesRegex(ReleaseError, "asset mismatch"):
            deployment_asset(self.api, values, self.deployment)
        self.api.pages = lambda *_a, **_k: [asset, asset]
        with self.assertRaisesRegex(ReleaseError, "duplicate Memories deployment asset"):
            deployment_asset(self.api, values, self.deployment)

    def test_memories_pair_must_validate_before_draft_creation(self):
        self.api.pages = lambda *_args, **_options: self.fail("draft read occurred before invalid pair refusal")
        with patch.object(draft, "strict_successor", return_value="v2.3.4"):
            self.git.ancestor = lambda *_: True
            with self.assertRaises(ReleaseError):
                draft.create_draft(self.git, self.api, sha=self.sha, version=VERSION, artifact_id=456,
                    digest=self.values["artifact-digest"], run_id=123, notes="No write", pair=self.values, run_attempt="1")
        self.assertEqual(self.read, [])

    def test_adopted_memories_without_companion_uses_standard_draft_and_publish(self):
        import release_publish as pub
        created = []
        bot = {"login": "github-actions[bot]"}
        def post_draft(payload):
            created.append(payload)
            return {"id": 901, "draft": True, "prerelease": False, "author": bot,
                    "tag_name": payload["tag_name"], "target_commitish": payload["target_commitish"],
                    "body": payload["body"]}
        self.api.post_draft = post_draft
        self.api.pages = lambda path, **_k: []
        self.api.get = lambda path, **_k: (
            {"id": 456, "name": "release", "digest": self.values["artifact-digest"], "expired": False,
             "expires_at": "2099-01-01T00:00:00Z", "workflow_run": {"id": 123, "head_sha": self.sha}}
            if path == f"/repos/{self.memories.REPOSITORY}/actions/artifacts/456"
            else {"id": 123, "status": "in_progress", "conclusion": None, "event": "workflow_dispatch",
                  "head_branch": "main", "head_sha": self.sha, "path": self.memories.PRODUCTION_WORKFLOW}
            if path == f"/repos/{self.memories.REPOSITORY}/actions/runs/123"
            else {"id": 901, "draft": True, "prerelease": False, "author": bot, "tag_name": "v" + VERSION,
                  "target_commitish": self.sha, "body": created[0]["body"]}
            if path == f"/repos/{self.memories.REPOSITORY}/releases/901"
            else []
            if path == f"/repos/{self.memories.REPOSITORY}/git/matching-refs/tags/v{VERSION}"
            else (_ for _ in ()).throw(AssertionError(f"unexpected GET {path}")))
        self.api.artifact_bytes = lambda artifact_id: self.payloads[456] if artifact_id == 456 else self.fail(str(artifact_id))
        self.api.status = lambda path, **_k: 404
        self.git.ancestor = lambda *_: True
        self.git.run = lambda *args: type("R", (), {"stdout": b"v2.3.4\n"})()
        emitted = []
        with patch.object(draft, "strict_successor", return_value="v2.3.4"):
            handoff = draft.create_draft(self.git, self.api, sha=self.sha, version=VERSION, artifact_id=456,
                digest=self.values["artifact-digest"], run_id=123, notes="Adopted Memories release",
                refresh=lambda *_a: None, emit=emitted.append, pair=None)
        self.assertEqual(handoff["draft-id"], "901")
        self.assertNotIn("companion-id", handoff)
        self.assertNotIn(draft.COMPANION_MARKER, created[0]["body"])
        with tempfile.TemporaryDirectory() as staging, patch.object(pub, "validate_source"):
            class FakeRegistry:
                def __init__(self, *_a): pass
                def preflight(self, *_a): pass
            values = pub.authenticate(self.git, self.api, {**handoff, "last-tag": "v2.3.4"}, Path(staging),
                f"{self.memories.REPOSITORY}/{self.memories.PRODUCTION_WORKFLOW}@refs/heads/main",
                registry=FakeRegistry)
        self.assertEqual(len(values["packages"]), 10)
        self.assertEqual(len(values["containers"]), 5)


if __name__ == "__main__":
    unittest.main()
