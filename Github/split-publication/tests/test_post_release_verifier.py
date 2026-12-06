"""Recorded GET replays, including the exact SDK's NuGet cryptography."""

from __future__ import annotations

import base64
import hashlib
import json
from http.client import IncompleteRead
import io
import os
from pathlib import Path
import tempfile
import zipfile
import unittest
from unittest import mock

import test_protected_publisher as publisher_tests
from test_protected_publisher import BASE, BUILDS, CANDIDATE, OTHER, NOW, ROOT, SLUG, canonical, zip_bytes
from test_split_publication import compliant_production_env

import archive_scan
import attestation
import descriptor
import graph
import handoff
import post_release as verifier
import post_release_action
from post_release_reads import Coordinate, FLAT_CONTAINER, Reads
import protected_publisher as fixed
import publication
import repository_signature


SIGNED = Path(__file__).parent / "fixtures/post-release/isexternalinit.1.0.3.nupkg.bin"
SIGNED_SHA = "51fc86ae3fa101fb2f4bf47bb65ba04d3a03fff6b1f45cb409a99e8a7467d405"
FINGERPRINT = "5A2901D6ADA3D18260B9C6DFE2133C95D74B9EEF6AE0E5DC334C8454D1477DF4"
PACKAGE, VERSION = "IsExternalInit", "1.0.3"
TAG = f"v{VERSION}"
FRONT, BUILDS_REPO = descriptor.FRONTCOMPOSER_REPOSITORY, descriptor.BUILDS_REPOSITORY
GITHUB = f"https://api.github.com/repos/{SLUG}"
BUILD_API = f"https://api.github.com/repos/{BUILDS_REPO.removeprefix('github.com/')}"
FRONT_OBJECT_API = f"https://api.github.com/repos/{FRONT.removeprefix('github.com/')}"
ACTIONS = GITHUB + "/actions"
VERIFIER_HEAD, VERIFIER_BASE, VERIFIER_PIN = ("a1" * 20, "a2" * 20, "a3" * 20)
CI, QUALITY, RELEASE, VERIFY = (
    Coordinate(publisher_tests.ci_run_coordinate()["run_id"], publisher_tests.ci_run_coordinate()["run_attempt"], CANDIDATE),
    Coordinate(publisher_tests.quality_run()["run_id"], publisher_tests.quality_run()["run_attempt"], CANDIDATE),
    Coordinate(40, 1, CANDIDATE), Coordinate(41, 1, VERIFIER_HEAD),
)
TOKEN = "fixture-secret-read-token"
PROVIDER_MESSAGE = "provider-body-must-not-leak"
STORAGE = "https://results.actions.githubusercontent.com/download?sig=private-url"
START, CREATED = "2026-12-06T11:45:00Z", "2026-12-06T12:15:00Z"
CI_START, CI_UPLOAD, CI_COMPLETE = "2026-12-06T10:50:00Z", "2026-12-06T11:15:00Z", "2026-12-06T11:30:00Z"
SOURCE_COMPLETE = "2026-12-06T11:55:00Z"
PACKAGE_URL = f"{FLAT_CONTAINER}/{PACKAGE.lower()}/{VERSION}/{PACKAGE.lower()}.{VERSION}.nupkg"


def data(value):
    return canonical.canonical_bytes(value)


def digest(value):
    return canonical.sha256_bytes(value)


def row(stage, caller, reusable, actions):
    record = {"stage": stage, "caller": {key: item for key, item in caller.items() if key != "commit"},
              "reusable": reusable, "actions": actions}
    return {**record, "closure_digest": canonical.canonical_digest(record)}


def run_url(coordinate):
    return f"{ACTIONS}/runs/{coordinate.run_id}/attempts/{coordinate.run_attempt}"


def list_url(coordinate):
    return f"{ACTIONS}/runs/{coordinate.run_id}/artifacts?per_page=100"


def corrupt_inflation(files, target):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, raw in files.items():
            archive.writestr(name, raw)
    raw = bytearray(output.getvalue())
    with zipfile.ZipFile(output) as archive:
        offset = archive.getinfo(target).header_offset
    start = offset + 30 + int.from_bytes(raw[offset + 26:offset + 28], "little") + int.from_bytes(
        raw[offset + 28:offset + 30], "little")
    raw[start] = 7  # Reserved DEFLATE block type.
    return bytes(raw)


class ReadTranscript:
    """Replay only the declared endpoints and assert what crosses each boundary."""

    def __init__(self):
        self.routes = {}
        self.recorded = []

    def set(self, url, payload=None, *, status=200, headers=None):
        body = payload if isinstance(payload, bytes) else data(payload)
        self.routes[url] = publication.Response(status, headers or {}, body)

    def json(self, url):
        return json.loads(self.routes[url].body)

    def get(self, url, headers, limit):
        return self.request("GET", url, headers, None, limit)

    def request(self, method, url, headers, body, limit):
        assert method == "GET" and body is None and 0 < limit <= archive_scan.RAW_LIMIT
        self.recorded.append((method, url, dict(headers), limit))
        if url.startswith("https://api.github.com/"):
            assert headers["authorization"] == "Bearer " + TOKEN
        elif url == STORAGE:
            assert not headers
        else:
            assert url == PACKAGE_URL and "authorization" not in headers
        if url not in self.routes:
            raise AssertionError(f"unrecorded provider read: {url}")
        return self.routes[url]


class Replay:
    def __init__(self):
        self.port = ReadTranscript()
        self.stage = verifier.Verification(VERIFY, "workflow_run", VERIFIER_PIN)
        self.release = RELEASE
        self.scenario = publisher_tests.Scenario(capability="unsupported")
        self.scenario.bundle = None
        self._objects = {}
        self._graph_links = {}
        self.record_context()
        self.record_original()
        self.external_absent()

    def record_context(self):
        action_bytes = (ROOT.parent / "verify-published-release/action.yml").read_bytes()
        caller_raw = f"jobs:\n  verify-published-release:\n    steps:\n      - uses: Hexalith/Hexalith.Builds/Github/verify-published-release@{VERIFIER_PIN}\n".encode()
        self.stage_row = row("post_release", {"repository": FRONT, "workflow_path": verifier.STAGE_WORKFLOW,
                                            "blob_sha256": digest(caller_raw)}, None,
                             [{"repository": BUILDS_REPO, "path": verifier.ACTION_PATH,
                               "commit": VERIFIER_PIN, "blob_sha256": digest(action_bytes)}])
        self.stage_policy = {"schema": verifier.POLICY_SCHEMA, "release_owner_logins": ["release-owner"],
                             "evaluator_authorizations": {"post_release": [self.stage_row]}}
        self.object(FRONT, VERIFIER_HEAD, verifier.STAGE_WORKFLOW, caller_raw)
        self.object(FRONT, VERIFIER_BASE, verifier.POLICY_PATH, data(self.stage_policy))
        self.object(BUILDS_REPO, VERIFIER_PIN, verifier.ACTION_PATH, action_bytes)
        self.run(VERIFY, verifier.STAGE_WORKFLOW, "workflow_run", status="in_progress", conclusion=None)
        self.compare(BUILDS_REPO, verifier.LINEAGE, VERIFIER_PIN)

    def object(self, repository, commit, path, raw):
        self._objects.setdefault((repository, commit), {})[path] = raw

    def _render_objects(self):
        for (repo, commit), files in self._objects.items():
            root = f"https://api.github.com/repos/{repo.removeprefix('github.com/')}"
            tree = hashlib.sha1(("tree-" + repo + commit).encode()).hexdigest()
            self.port.set(f"{root}/git/commits/{commit}", {"sha": commit, "tree": {"sha": tree},
                          "parents": [{"sha": VERIFIER_BASE if commit == VERIFIER_HEAD else BASE}]
                                     if commit in (VERIFIER_HEAD, CANDIDATE) else []})
            rows = []
            for name, raw in files.items():
                oid = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
                rows.append({"mode": "100644", "sha": oid, "path": name})
                self.port.set(f"{root}/git/blobs/{oid}", {"sha": oid, "size": len(raw), "encoding": "base64",
                                                        "content": base64.encodebytes(raw).decode()})
            for name, oid in self._graph_links.get((repo, commit), {}).items():
                rows.append({"mode": "160000", "sha": oid, "path": name})
            self.port.set(f"{root}/git/trees/{tree}?recursive=1", {"sha": tree, "truncated": False, "tree": rows})

    def compare(self, repository, base, head, *, files=None):
        root = f"https://api.github.com/repos/{repository.removeprefix('github.com/')}"
        self.port.set(f"{root}/compare/{base}...{head}?per_page=1",
                      {"status": "ahead", "merge_base_commit": {"sha": base}, "files": files or []})

    def run(self, coordinate, workflow, event, *, status="completed", conclusion="success"):
        references = []
        if workflow == ".github/workflows/ci.yml":
            references = [{"path": f"Hexalith/Hexalith.Builds/{descriptor.BUILDS_CI_WORKFLOW}@{BUILDS}", "sha": BUILDS}]
        if workflow == descriptor.FRONTCOMPOSER_RELEASE_WORKFLOW:
            references = [{"path": f"{SLUG}/{descriptor.FRONTCOMPOSER_PUBLISH_WORKFLOW}@refs/heads/main",
                           "sha": coordinate.head_sha, "ref": "refs/heads/main"}]
        is_source = workflow in (".github/workflows/ci.yml", ".github/workflows/quality.yml")
        document = {
            "id": coordinate.run_id, "run_attempt": coordinate.run_attempt, "head_sha": coordinate.head_sha,
            "path": workflow, "event": event, "head_branch": "main", "status": status, "conclusion": conclusion,
            "run_started_at": CI_START if is_source else START,
            "updated_at": CI_COMPLETE if is_source else CREATED,
            "repository": {"id": 101, "full_name": SLUG, "owner": {"id": 111}},
            "head_repository": {"id": 101, "full_name": SLUG}, "referenced_workflows": references,
            "actor": {"login": "dispatcher", "id": 32}, "triggering_actor": {"login": "dispatcher", "id": 32},
        }
        self.port.set(run_url(coordinate), document)
        if workflow == descriptor.FRONTCOMPOSER_RELEASE_WORKFLOW:
            self.port.set(f"{ACTIONS}/runs/{coordinate.run_id}", document)

    def record_jobs(self, *, publisher="success", builder="success", emitter="success"):
        def job(name, conclusion, steps=()):
            return {"id": len(jobs) + 10, "run_id": self.release.run_id,
                    "name": name, "status": "completed", "conclusion": conclusion, "started_at": START,
                    "completed_at": SOURCE_COMPLETE if name == "verify-source" else CREATED,
                    "steps": [{"name": step, "status": "completed", "conclusion": "success"} for step in steps]}
        jobs = []
        for name in ("verify-source", "verify-release-policy"):
            jobs.append(job(name, "success"))
        jobs.append(job(verifier.JOB_NAMES["build-publication-candidate"], builder))
        jobs.append(job(verifier.PUBLISHER_JOB, publisher, (verifier.ROLES["marker"][2], verifier.ROLES["publisher"][2])
                        if publisher != "skipped" else ()))
        jobs.append(job(verifier.EMITTER_JOB, emitter))
        self.port.set(run_url(self.release) + "/jobs?per_page=100", {"jobs": jobs, "total_count": len(jobs)})

    def artifact(self, coordinate, name, artifact_id, raw, *, storage=None):
        item = {"id": artifact_id, "name": name, "digest": "sha256:" + digest(raw), "created_at": CI_UPLOAD if coordinate.run_id == CI.run_id else CREATED,
                "expired": False, "workflow_run": {"id": coordinate.run_id, "head_sha": coordinate.head_sha,
                  "head_branch": "main", "repository_id": 101, "head_repository_id": 101}}
        url = f"{ACTIONS}/artifacts/{artifact_id}/zip"
        if storage:
            self.port.set(url, status=302, headers={"location": storage})
            self.port.set(storage, raw)
        else:
            self.port.set(url, raw)
        return item

    def list_artifacts(self, coordinate, items):
        self.port.set(list_url(coordinate), {"artifacts": items, "total_count": len(items)})

    def record_original(self):
        source = self.scenario
        candidate_files = {path: path.encode() for path in canonical.RELEASE_DEFINITION_FILES
                           if not path.startswith("references/Hexalith.Builds/")}
        candidate_files["eng/release-package-inventory.json"] = data(
            {"packages": [{"package_id": PACKAGE, "packable": True}]})
        candidate_files[".github/workflows/ci.yml"] = (
            "name: CI\non: push\njobs:\n  ci:\n    uses: Hexalith/Hexalith.Builds/"
            f"{descriptor.BUILDS_CI_WORKFLOW}@{BUILDS}\n"
        ).encode()
        candidate_files[descriptor.FRONTCOMPOSER_RELEASE_WORKFLOW] = (
            "name: Release\non: workflow_dispatch\njobs:\n  release:\n"
            f"    uses: ./{descriptor.FRONTCOMPOSER_PUBLISH_WORKFLOW}\n"
            "  build-publication-candidate:\n    runs-on: ubuntu-24.04\n    steps:\n"
            f"      - uses: Hexalith/Hexalith.Builds/Github/verify-publication-candidate@{BUILDS}\n"
            "  emit-verification-handoff:\n    runs-on: ubuntu-24.04\n    steps:\n"
            f"      - uses: Hexalith/Hexalith.Builds/Github/emit-release-handoff@{BUILDS}\n"
        ).encode()
        candidate_files[descriptor.FRONTCOMPOSER_PUBLISH_WORKFLOW] = (
            "name: Publisher\non: workflow_call\njobs:\n  publish-publication-candidate:\n"
            "    runs-on: ubuntu-24.04\n    steps:\n"
            f"      - uses: Hexalith/Hexalith.Builds/Github/publish-domain-release@{BUILDS}\n"
        ).encode()
        self._graph_links[(FRONT, CANDIDATE)] = {"references/Hexalith.Builds": BUILDS}
        catalog = b"<Project />"
        candidate_files[".gitmodules"] = (b'[submodule "references/Hexalith.Builds"]\n'
            b'  path = references/Hexalith.Builds\n'
            b'  url = https://github.com/Hexalith/Hexalith.Builds.git\n')
        for path, payload in candidate_files.items():
            self.object(FRONT, CANDIDATE, path, payload)
        self.object(BUILDS_REPO, BUILDS, graph.CATALOG_PATH, catalog)
        self.object(BUILDS_REPO, BUILDS, "Github/split-publication/attestation.py", (ROOT / "attestation.py").read_bytes())
        self.compare(BUILDS_REPO, verifier.LINEAGE, BUILDS)
        self.compare(FRONT, BASE, CANDIDATE)
        self.compare(FRONT, OTHER, BASE)
        release_eval = source.evaluator
        for workflow in (release_eval["caller"], release_eval["reusable"]):
            workflow["blob_sha256"] = digest(candidate_files[workflow["workflow_path"]])
        self.object(FRONT, OTHER, release_eval["reusable"]["workflow_path"],
                    candidate_files[release_eval["reusable"]["workflow_path"]])
        for item in release_eval["actions"]:
            self.object(BUILDS_REPO, BUILDS, item["path"], (ROOT.parent.parent / item["path"]).read_bytes())
        ci_eval = json.loads(source.ci_raw)["evaluator"]
        ci_eval["caller"]["blob_sha256"] = digest(candidate_files[".github/workflows/ci.yml"])
        self.object(BUILDS_REPO, BUILDS, descriptor.BUILDS_CI_WORKFLOW, b"jobs: {}\n")
        ci_eval["reusable"]["blob_sha256"] = digest(b"jobs: {}\n")
        for evaluator in (release_eval, ci_eval):
            evaluator["definition_digest"] = canonical.canonical_digest(
                {key: value for key, value in evaluator.items() if key != "definition_digest"})
        source.policy.update(schema=verifier.POLICY_SCHEMA, release_package_ids=[PACKAGE],
                             trusted_identities=[{"identity": FRONT}, {"identity": BUILDS_REPO}])
        source.policy["evaluator_authorizations"] = {
            "ci": [row("ci", ci_eval["caller"], ci_eval["reusable"], ci_eval["actions"])],
            "release": [row("release", release_eval["caller"], {**release_eval["reusable"], "commit": OTHER},
                            release_eval["actions"])],
        }
        policy_raw = data(source.policy)
        source.policy_projection["sha256"] = digest(policy_raw)
        self.object(FRONT, BASE, verifier.POLICY_PATH, policy_raw)
        self._render_objects()
        reads = Reads(self.port, TOKEN)
        self.definition = verifier._fingerprints(reads, CANDIDATE)
        graph_doc = graph.reconstruct_graph(reads, FRONT, CANDIDATE, {FRONT, BUILDS_REPO})
        ci_doc = json.loads(source.ci_raw)
        ci_doc.update(evaluator=ci_eval, dependency_policy=source.policy_projection, dependency_graph=graph_doc)
        source.ci_raw = (json.dumps(ci_doc, indent=2) + "\n").replace("\n", "\r\n").encode()
        self.ci_raw = source.ci_raw
        for name in list(source.members):
            if name.endswith((".nupkg", ".snupkg")):
                del source.members[name]
        unsigned = zip_bytes([(name, raw) for name, raw in repository_signature.members(SIGNED.read_bytes()).items()
                              if name != repository_signature.SIGNATURE])
        symbol = zip_bytes([(f"{PACKAGE}.nuspec", f"<package><metadata><id>{PACKAGE}</id>"
                           f"<version>{VERSION}</version></metadata></package>".encode())])
        source.members[f"packages/{PACKAGE}.{VERSION}.nupkg"] = unsigned
        source.members[f"packages/{PACKAGE}.{VERSION}.snupkg"] = symbol
        source.descriptor.update(ci_handoff_sha256=digest(source.ci_raw), dependency_policy=source.policy_projection,
                                 evaluator=release_eval)
        source.descriptor["release_plan"].update(version=VERSION, tag=TAG)
        source.descriptor["files"] = [
            {"path": path, "asset_name": None if path == "release-notes.md" else Path(path).name,
             "role": ("package" if path.endswith(".nupkg") else "symbol" if path.endswith(".snupkg")
                      else "release-metadata" if path == "release-notes.md" else "evidence"),
             "sha256": digest(value), "size": len(value)}
            for path, value in sorted(source.members.items())]
        source.archive = source.make_archive()
        source.candidate_inputs.update(archive=source.archive, archive_sha256=digest(source.archive),
                                       ci_raw=source.ci_raw, ci_sha256=digest(source.ci_raw),
                                       policy_projection=source.policy_projection, policy_raw=policy_raw)
        snapshot = fixed.verify_publication_candidate(run=source.run, **source.candidate_inputs)
        provenance = fixed._provenance(snapshot, release_eval, BUILDS)
        request = {
            "schema": attestation.FALLBACK_REQUEST_SCHEMA, "candidate": CANDIDATE,
            "ci_run": source.ci_run, "reason": "github-attestations-unavailable", "requested_by": "dispatcher",
            "created_at": "2026-12-06T11:00:00Z", "expires_at": "2026-12-06T13:00:00Z",
            "authority": {"policy_commit": BASE, "policy_sha256": source.policy_projection["sha256"]},
            "fingerprints_sha256": attestation.fallback_digest({
                **{name: self.definition[name] for name in canonical.FALLBACK_INVALIDATION_FILES},
                "helper_version": attestation.helper_version_digest(),
            }, self.definition["eng/release-package-inventory.json"], graph_doc["graph_digest"],
                source.policy_projection["sha256"], provenance["definition_digest"]),
        }
        source.approvals["approvals"][0]["comment"] = f"hexalith-attestation-fallback-v1:{digest(data(request))}:40:1"
        source.fallback = {"http_date": "Sun, 06 Dec 2026 12:00:00 GMT",
                           "encoded_request": base64.urlsafe_b64encode(data(request)).rstrip(b"=").decode()}
        record = fixed.new_result(source.run)
        source.terminal = {}
        prepared = fixed.prepare_publication(
            run=source.run, read_candidate=lambda: source.candidate_inputs, publish_gate="true",
            builds_execution_sha=BUILDS, read_approvals=lambda: source.approvals,
            read_authorization=lambda: (None, source.fallback), definition_fingerprints=lambda: self.definition,
            environment=source.environment, now=lambda: NOW, object_reader=reads,
            list_run_artifacts=lambda _: source.artifacts, record=record, evidence=source.terminal,
        )
        self.assets = prepared.assets
        record.update(publication_started=True, github_release_id=77)
        fixed.record_success(record, prepared)
        source.terminal[fixed.RESULT_NAME] = data(record)
        source.marker = fixed.marker_bytes(source.run, prepared.plan, NOW)
        handoff_input = source.handoff_input(record)
        handoff_input["release"].update(version=VERSION, tag=TAG)
        self.handoff = source.emit(handoff_input, marker_archive=source.marker_archive,
                                   publisher_raw=source.terminal[fixed.RESULT_NAME])[verifier.HANDOFF_FILE]
        self.assert_handoff()
        self.run(RELEASE, descriptor.FRONTCOMPOSER_RELEASE_WORKFLOW, "workflow_dispatch")
        self.record_jobs()
        self.record_artifacts()
        self.run(CI, ".github/workflows/ci.yml", "push")
        self.run(QUALITY, ".github/workflows/quality.yml", "push")
        self.list_artifacts(CI, [self.artifact(
            CI, f"dependency-release-handoff-{CI.run_id}-{CI.run_attempt}", 12,
            zip_bytes([(fixed.CI_NAME, source.ci_raw)]))])
        env, policies = compliant_production_env()
        root = GITHUB + "/environments/production"
        self.port.set(root, env)
        self.port.set(root + "/deployment-branch-policies?per_page=100",
                      {"total_count": len(policies), "branch_policies": policies})
        self.port.set(f"{ACTIONS}/runs/40/approvals", source.approvals["approvals"])
        self.port.recorded.clear()

    def assert_handoff(self):
        if not isinstance(self.handoff, bytes):
            raise AssertionError("fixture producer did not emit the original handoff")

    def record_artifacts(self, *, missing=(), copy=None, extra=()):
        source = self.scenario
        choices = {
            "candidate": (86, source.archive),
            "marker": (88, source.marker_archive),
            "publisher": (89, zip_bytes(sorted(source.terminal.items()))),
            "handoff": (90, zip_bytes([(verifier.HANDOFF_FILE, self.handoff),
                                       (fixed.CI_NAME, self.ci_raw if copy is None else copy), *extra])),
        }
        self.list_artifacts(self.release, [
            self.artifact(self.release, f"{verifier.ROLES[role][0]}-{self.release.run_id}-{self.release.run_attempt}",
                          artifact_id, raw, storage=STORAGE if role == "marker" else None)
            for role, (artifact_id, raw) in choices.items() if role not in missing])

    def external_absent(self):
        self.port.set(GITHUB + f"/releases/tags/{TAG}", status=404)
        self.port.set(GITHUB + "/releases?per_page=100", [])
        self.port.set(GITHUB + f"/git/ref/tags/{TAG}", status=404)
        self.port.set(PACKAGE_URL, status=404)

    def external_present(self, *, mutable=False, changed_asset=False, nuget=None):
        self.port.set(GITHUB + f"/releases/tags/{TAG}",
                      {"id": 77, "tag_name": TAG, "draft": False, "prerelease": False, "immutable": not mutable})
        self.port.set(GITHUB + f"/git/ref/tags/{TAG}", {"ref": "refs/tags/" + TAG,
                                                        "object": {"type": "commit", "sha": CANDIDATE}})
        assets = []
        for i, (name, value) in enumerate(sorted(self.assets.items()), 200):
            assets.append({"name": name, "id": i, "size": len(value), "state": "uploaded", "digest": "sha256:" + digest(value)})
            self.port.set(GITHUB + f"/releases/assets/{i}", b"x" * len(value) if changed_asset and i == 200 else value)
        self.port.set(GITHUB + "/releases/77/assets?per_page=100", assets)
        self.port.set(PACKAGE_URL, SIGNED.read_bytes() if nuget is None else nuget)

    def observe(self):
        self._render_objects()
        return verifier.verify(Reads(self.port, TOKEN, resolve_host=lambda _: ["8.8.8.8"]), self.stage, self.release)


class PostReleaseVerifierTests(unittest.TestCase):
    def test_exact_original_provenance_assets_and_real_registry_signature(self):
        replay = Replay()
        replay.external_present()
        facts = replay.observe()
        self.assertEqual([], facts["problems"])
        self.assertEqual(VERIFIER_PIN, facts["verification"]["builds_execution_sha"])
        self.assertEqual(VERIFIER_BASE, facts["verification"]["policy"]["commit"])
        wire = facts["verification"]["evaluator"]
        self.assertEqual({"caller", "reusable", "actions", "definition_digest"}, set(wire))
        self.assertEqual(canonical.canonical_digest({key: value for key, value in wire.items()
                                                    if key != "definition_digest"}), wire["definition_digest"])
        self.assertNotEqual(wire["definition_digest"], facts["verification"]["closure_digest"])
        self.assertEqual(BUILDS, facts["historical_policy"]["builds_execution_sha"])
        for role in ("ci", "release"):
            self.assertNotEqual(facts["historical_policy"][f"{role}_closure_sha256"],
                                facts["historical_policy"][f"{role}_evaluator"]["definition_digest"])
        self.assertEqual(BASE, facts["historical_policy"]["policy"]["commit"])
        self.assertEqual(CI.run_id, facts["ci"]["run"]["run_id"])
        self.assertEqual(QUALITY.run_id, facts["quality"]["run"]["run_id"])
        self.assertTrue(facts["ci"]["copy_matches"])
        self.assertEqual(verifier.State.PRESENT, facts["publication_started"])
        self.assertEqual("approved-unsupported", facts["provenance"]["status"])
        self.assertTrue(facts["github_release"]["immutable"])
        self.assertTrue(all(item["matches_original"] for item in facts["assets"]))
        self.assertEqual(FINGERPRINT, facts["packages"][0]["signer"]["fingerprint_sha256"])
        self.assertEqual(SIGNED_SHA, facts["packages"][0]["signer"]["sha256"])
        self.assertTrue(facts["packages"][0]["matches_original"])
        self.assertIn(("GET", STORAGE, {}, handoff.MARKER_ARCHIVE_LIMIT), replay.port.recorded)
        self.assertTrue(all(method == "GET" for method, *_ in replay.port.recorded))
        self.assertNotIn(TOKEN, data(facts).decode())
        self.assertNotIn(STORAGE, data(facts).decode())

    def test_reads_marker_and_zero_external_bytes_when_required_archive_is_missing(self):
        replay = Replay()
        replay.record_artifacts(missing=("handoff", "candidate"))
        replay.record_jobs(publisher="failure", emitter="failure")
        replay.run(RELEASE, descriptor.FRONTCOMPOSER_RELEASE_WORKFLOW, "workflow_dispatch", conclusion="failure")
        facts = replay.observe()
        self.assertIn("required-handoff-artifact-missing", facts["problems"])
        self.assertIn("required-candidate-artifact-missing", facts["problems"])
        self.assertEqual(verifier.State.PRESENT, facts["publication_started"])
        self.assertEqual(verifier.State.PRESENT, facts["publisher"]["state"])
        self.assertEqual(verifier.State.ABSENT, facts["visible_external_effects"])
        self.assertEqual(verifier.State.ABSENT, facts["github_release"]["state"])
        self.assertEqual(verifier.State.ABSENT, facts["github_tag"]["state"])
        self.assertEqual(verifier.State.ABSENT, facts["packages"][0]["state"])
        self.assertEqual(verifier.State.UNKNOWN, facts["github_draft"]["state"])
        self.assertEqual(verifier.State.UNKNOWN, facts["external_effects"])
        self.assertNotIn("disposition", facts)

    def test_visible_draft_counts_as_an_effect_without_wider_reads(self):
        replay = Replay()
        replay.record_artifacts(missing=("handoff", "candidate"))
        replay.record_jobs(publisher="failure", emitter="failure")
        replay.run(RELEASE, descriptor.FRONTCOMPOSER_RELEASE_WORKFLOW, "workflow_dispatch", conclusion="failure")
        replay.port.set(GITHUB + "/releases?per_page=100",
                        [{"id": 77, "tag_name": TAG, "draft": True, "prerelease": False, "immutable": False}])
        replay.port.set(GITHUB + "/releases/77/assets?per_page=100", [])
        facts = replay.observe()
        self.assertEqual(verifier.State.PRESENT, facts["github_draft"]["state"])
        self.assertEqual(verifier.State.PRESENT, facts["external_effects"])
        self.assertEqual(verifier.State.ABSENT, facts["github_tag"]["state"])
        self.assertEqual(verifier.State.ABSENT, facts["packages"][0]["state"])
        self.assertEqual(verifier.State.PRESENT, facts["publication_started"])

    def test_enabled_success_with_no_start_cannot_verify_even_when_upload_step_skipped_or_missing(self):
        for step_present in (True, False):
            with self.subTest(step_present=step_present):
                replay = Replay()
                source = replay.scenario
                inactive = {**fixed.new_result(source.run), "prepublication_denial": None}
                original = json.loads(replay.handoff)
                original.update(publication_started_artifact=None, manifest=None, attestation=None, assets=[])
                original["release"].update(publication_started=False, published=False, github_release_id=None)
                source.terminal = {fixed.RESULT_NAME: data(inactive)}
                original["publisher_evidence"].update(
                    archive_sha256=digest(zip_bytes(sorted(source.terminal.items()))),
                    result_sha256=digest(source.terminal[fixed.RESULT_NAME]))
                replay.handoff = data(original)
                replay.record_artifacts(missing=("marker",))
                route = run_url(RELEASE) + "/jobs?per_page=100"
                job_list = replay.port.json(route)
                publisher = next(job for job in job_list["jobs"] if job["name"] == verifier.PUBLISHER_JOB)
                if step_present:
                    publisher["steps"][0]["conclusion"] = "skipped"
                else:
                    publisher["steps"].pop(0)
                replay.port.set(route, job_list)
                facts = replay.observe()
                self.assertIn("required-marker-artifact-missing", facts["problems"])
                self.assertIn("publisher-success-without-publication", facts["problems"])
                self.assertEqual(verifier.State.UNKNOWN, facts["publication_started"])
                self.assertEqual(verifier.State.PRESENT, facts["publisher"]["state"])
                self.assertEqual(verifier.State.UNKNOWN, facts["external_effects"])

    def test_genuine_gate_skips_preserve_literal_gate_and_review_context(self):
        for gate in ("FALSE", None):
            with self.subTest(gate=gate):
                replay = Replay()
                original = json.loads(replay.handoff)
                original.update(publication_started_artifact=None, publisher_evidence=None, manifest=None,
                                attestation=None, assets=[])
                original["release"].update(publication_started=False, published=False, github_release_id=None,
                                           publish_gate_variable=gate)
                original["release_run"]["job_results"]["release"] = "skipped"
                replay.handoff = data(original)
                replay.record_artifacts(missing=("marker", "publisher"))
                replay.record_jobs(publisher="skipped")
                replay.port.set(f"{ACTIONS}/runs/40/approvals", [])
                facts = replay.observe()
                self.assertEqual([], facts["problems"])
                self.assertEqual(gate, facts["handoff"]["publish_gate_variable"])
                self.assertEqual(32, facts["actors"]["triggering_actor_id"])
                self.assertEqual(11, facts["environment_protection"]["required_reviewers"][0]["id"])
                self.assertEqual(verifier.State.ABSENT, facts["production_reviews"]["state"])
                self.assertEqual(verifier.State.UNKNOWN, facts["approval"]["state"])
                self.assertEqual(verifier.State.ABSENT, facts["external_effects"])
                self.assertEqual(verifier.State.UNKNOWN, facts["github_draft"]["state"])

    def test_called_workflow_path_and_sha_bind_independent_run_metadata(self):
        for coordinate, changed, value, problem in (
                (CI, "path", f"Hexalith/Hexalith.Builds/{descriptor.BUILDS_CI_WORKFLOW}@main", "ci-handoff-invalid"),
                (RELEASE, "sha", OTHER, "release-reusable-invalid")):
            with self.subTest(attempt=coordinate):
                replay = Replay()
                route = run_url(coordinate)
                response = replay.port.json(route)
                response["referenced_workflows"][0][changed] = value
                replay.port.set(route, response)
                facts = replay.observe()
                self.assertIn(problem, facts["problems"])
                self.assertNotIn("release_evaluator", facts["historical_policy"])
                self.assertEqual(verifier.State.PRESENT, facts["publisher"]["state"])

    def test_late_same_sha_ci_or_quality_success_never_substitutes_original_selection(self):
        for coordinate, part in ((CI, "ci"), (QUALITY, "quality")):
            with self.subTest(part=part):
                replay = Replay()
                route = run_url(coordinate)
                replay.port.set(route, {**replay.port.json(route), "updated_at": CREATED})
                facts = replay.observe()
                self.assertEqual(verifier.State.UNKNOWN, facts[part]["state"])
                self.assertIn("ci-handoff-invalid" if part == "ci" else "quality-run-invalid", facts["problems"])
                self.assertEqual(verifier.State.PRESENT, facts["publication_started"])

    def test_run_scoped_review_is_not_attributed_to_attempt_one_after_later_rerun(self):
        for when in ("already", "during"):
            with self.subTest(when=when):
                replay = Replay()
                current = f"{ACTIONS}/runs/40"
                approvals = current + "/approvals"
                later = {**replay.port.json(current), "run_attempt": 2}
                original_get = replay.port.get
                if when == "already":
                    replay.port.set(current, later)

                def changed_during_read(url, headers, limit):
                    response = original_get(url, headers, limit)
                    if when == "during" and url == approvals:
                        replay.port.set(current, later)
                    return response

                with mock.patch.object(replay.port, "get", side_effect=changed_during_read):
                    facts = replay.observe()
                self.assertIn("production-reviews-invalid", facts["problems"])
                self.assertEqual(verifier.State.UNKNOWN, facts["production_reviews"]["state"])
                self.assertEqual(verifier.State.UNKNOWN, facts["approval"]["state"])
                self.assertEqual(verifier.State.PRESENT, facts["publication_started"])

    def test_historical_policy_loss_keeps_review_identity_but_never_uses_new_stage_owners(self):
        for fault in ("missing", "mismatched"):
            with self.subTest(fault=fault):
                replay = Replay()
                replay.stage_policy["release_owner_logins"] = ["later-owner"]
                replay.object(FRONT, VERIFIER_BASE, verifier.POLICY_PATH, data(replay.stage_policy))
                if fault == "missing":
                    del replay._objects[(FRONT, BASE)][verifier.POLICY_PATH]
                else:
                    replay.object(FRONT, BASE, verifier.POLICY_PATH,
                                  data({**replay.scenario.policy, "release_owner_logins": ["later-owner"]}))
                route = f"{ACTIONS}/runs/40/approvals"
                rows = replay.port.json(route)
                rows[0]["user"] = {"id": 123, "login": "Later-Owner"}
                replay.port.set(route, rows)
                facts = replay.observe()
                self.assertEqual(verifier.State.PRESENT, facts["ci"]["state"])
                self.assertIn("original-approval-policy-inconclusive", facts["problems"])
                self.assertEqual(verifier.State.UNKNOWN, facts["approval"]["state"])
                self.assertEqual("Later-Owner", facts["production_reviews"]["reviewers"][0]["login"])

    def test_publisher_result_survives_missing_or_corrupt_auxiliary_bytes(self):
        for failure in ("missing", "corrupt", "inflation"):
            with self.subTest(failure=failure):
                replay = Replay()
                files = dict(replay.scenario.terminal)
                auxiliary_name = "attestation-fallback-authorization.json"
                if failure == "missing":
                    del files[auxiliary_name]
                elif failure == "corrupt":
                    files[auxiliary_name] += b"changed"
                raw = (corrupt_inflation(files, auxiliary_name) if failure == "inflation"
                       else zip_bytes(sorted(files.items())))
                listing = replay.port.json(list_url(RELEASE))["artifacts"]
                for index, artifact in enumerate(listing):
                    if artifact["id"] == 89:
                        listing[index] = replay.artifact(RELEASE, artifact["name"], 89, raw)
                replay.list_artifacts(RELEASE, listing)
                facts = replay.observe()
                self.assertIn("publisher-authorization-missing" if failure == "missing"
                              else "publisher-authorization-invalid", facts["problems"])
                self.assertEqual(verifier.State.PRESENT, facts["publisher"]["state"])
                self.assertEqual(verifier.State.PRESENT, facts["publication_started"])
                self.assertEqual(verifier.State.PRESENT, facts["manifest"]["state"])
                self.assertEqual(verifier.State.UNKNOWN, facts["provenance"]["state"])

    def test_partial_http_and_package_inflation_do_not_erase_earlier_facts(self):
        for error in ("length", "exception", "inflation"):
            with self.subTest(error=error):
                replay = Replay()
                handoff_url = f"{ACTIONS}/artifacts/90/zip"
                original_get = replay.port.get
                replay.external_present()
                if error == "length":
                    replay.port.set(handoff_url, b"cut short", headers={"content-length": "500"})
                if error == "inflation":
                    package = repository_signature.members(SIGNED.read_bytes())
                    name = next(name for name in package if name.endswith(".cs"))
                    replay.port.set(PACKAGE_URL, corrupt_inflation(package, name))

                def broken_get(url, headers, limit):
                    if error == "exception" and url == handoff_url:
                        raise IncompleteRead(PROVIDER_MESSAGE.encode(), 500)
                    return original_get(url, headers, limit)

                with mock.patch.object(replay.port, "get", side_effect=broken_get):
                    facts = replay.observe()
                self.assertIn("nuget-signature-invalid" if error == "inflation" else "handoff-artifact-unavailable",
                              facts["problems"])
                self.assertEqual(verifier.State.PRESENT, facts["publication_started"])
                self.assertEqual(verifier.State.PRESENT, facts["publisher"]["state"])
                self.assertNotIn(PROVIDER_MESSAGE, data(facts).decode())

    def test_mismatched_ci_copy_does_not_replace_exact_ci_bytes_or_erase_publisher_facts(self):
        replay = Replay()
        replay.record_artifacts(copy=replay.ci_raw.replace(b"\r\n", b"\n"))
        facts = replay.observe()
        self.assertIn("ci-normative-copy-mismatch", facts["problems"])
        self.assertFalse(facts["ci"]["copy_matches"])
        self.assertEqual(digest(replay.ci_raw), facts["ci"]["evidence_sha256"])
        self.assertEqual(verifier.State.PRESENT, facts["publisher"]["state"])

    def test_deferred_mixture_is_not_a_valid_handoff(self):
        replay = Replay()
        replay.record_artifacts(extra=((verifier.DEFERRED_FILE, b"{}"),))
        facts = replay.observe()
        self.assertIn("handoff-invalid", facts["problems"])
        self.assertEqual(verifier.State.UNKNOWN, facts["handoff"]["state"])
        self.assertEqual(verifier.State.PRESENT, facts["publication_started"])

    def test_only_original_ci_attempt_can_support_deferred_absence(self):
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                replay = Replay()
                coord = Coordinate(CI.run_id, attempt, CANDIDATE)
                replay.run(coord, ".github/workflows/ci.yml", "push")
                replay.port.set(run_url(coord), {**replay.port.json(run_url(coord)), "updated_at": START})
                replay.port.set(f"{ACTIONS}/workflows/ci.yml/runs?event=push&branch=main&head_sha={CANDIDATE}&per_page=100",
                                {"total_count": 1, "workflow_runs": [replay.port.json(run_url(coord))]})
                replay.list_artifacts(coord, [])
                replay.port.set(f"{ACTIONS}/runs/40/approvals", [])
                replay.record_jobs(builder="skipped", publisher="skipped")
                jobs_route = run_url(RELEASE) + "/jobs?per_page=100"
                job_response = replay.port.json(jobs_route)
                for job in job_response["jobs"]:
                    if job["name"] == "verify-source":
                        job["conclusion"] = "failure"
                replay.port.set(jobs_route, job_response)
                replay.run(RELEASE, descriptor.FRONTCOMPOSER_RELEASE_WORKFLOW, "workflow_dispatch", conclusion="failure")
                projected = dict.fromkeys(handoff.RELEASE_DIRECT_JOBS, "skipped")
                projected.update({"verify-source": "failure", "verify-release-policy": "success"})
                deferred = handoff.build_deferred_handoff({
                    "release_run": replay.scenario.run.coordinate(), "candidate": CANDIDATE, "job_results": projected,
                    "publish_gate_variable": None, "error": PROVIDER_MESSAGE,
                })
                replay.list_artifacts(RELEASE, [replay.artifact(
                    RELEASE, "release-verification-handoff-40-1", 90, zip_bytes([(verifier.DEFERRED_FILE, data(deferred))]))])
                facts = replay.observe()
                if attempt == 1:
                    self.assertEqual(["deferred-proof-inconclusive"], facts["problems"])
                    self.assertEqual(verifier.State.ABSENT, facts["ci"]["state"])
                    self.assertEqual(verifier.State.PRESENT, facts["handoff"]["state"])
                    self.assertEqual(verifier.State.ABSENT, facts["production_reviews"]["state"])
                    self.assertEqual(verifier.State.UNKNOWN, facts["external_effects"])
                else:
                    self.assertIn("deferred-ci-absence-invalid", facts["problems"])
                    self.assertEqual(verifier.State.UNKNOWN, facts["ci"]["state"])
                self.assertNotIn(PROVIDER_MESSAGE, data(facts).decode())

    def test_unrelated_malformed_job_does_not_erase_original_marker(self):
        replay = Replay()
        route = run_url(RELEASE) + "/jobs?per_page=100"
        response = replay.port.json(route)
        response["jobs"][0]["id"] = None
        replay.port.set(route, response)
        facts = replay.observe()
        self.assertIn("release-job-topology-invalid", facts["problems"])
        self.assertEqual(verifier.State.PRESENT, facts["publication_started"])
        self.assertEqual(verifier.State.PRESENT, facts["publisher"]["state"])

    def test_historical_blob_drift_is_not_covered_by_new_verifier_policy(self):
        replay = Replay()
        replay.object(FRONT, OTHER, descriptor.FRONTCOMPOSER_PUBLISH_WORKFLOW, b"wrong reviewed publisher")
        facts = replay.observe()
        self.assertIn("historical-evaluators-invalid", facts["problems"])
        self.assertEqual(VERIFIER_PIN, facts["verification"]["builds_execution_sha"])
        self.assertIsNone(facts["historical_policy"].get("builds_execution_sha"))
        self.assertEqual(verifier.State.PRESENT, facts["publisher"]["state"])

    def test_duplicate_evidence_does_not_discard_independent_marker(self):
        replay = Replay()
        listing = replay.port.json(list_url(RELEASE))["artifacts"]
        listing.append({**listing[-1], "id": 191})
        replay.list_artifacts(RELEASE, listing)
        facts = replay.observe()
        self.assertIn("release-artifact-inventory-invalid", facts["problems"])
        self.assertIn("handoff-artifact-invalid", facts["problems"])
        self.assertEqual(verifier.State.PRESENT, facts["publication_started"])

    def test_primary_archive_transport_error_is_not_absence(self):
        replay = Replay()
        replay.port.set(f"{ACTIONS}/artifacts/90/zip", PROVIDER_MESSAGE.encode(), status=503)
        facts = replay.observe()
        self.assertIn("handoff-artifact-unavailable", facts["problems"])
        self.assertEqual(verifier.State.UNKNOWN, facts["artifacts"]["handoff"]["state"])
        self.assertEqual(verifier.State.PRESENT, facts["publication_started"])
        self.assertNotIn(PROVIDER_MESSAGE, data(facts).decode())

    def test_partial_external_api_error_cannot_establish_absence(self):
        replay = Replay()
        replay.record_artifacts(missing=("handoff", "candidate"))
        replay.record_jobs(publisher="failure", emitter="failure")
        replay.port.set(PACKAGE_URL, PROVIDER_MESSAGE.encode(), status=503)
        facts = replay.observe()
        self.assertIn("nuget-package-unavailable", facts["problems"])
        self.assertEqual(verifier.State.UNKNOWN, facts["external_effects"])
        self.assertEqual(verifier.State.UNKNOWN, facts["packages"][0]["state"])
        self.assertEqual(verifier.State.PRESENT, facts["publication_started"])

    def test_expired_and_squatted_archives_do_not_authenticate(self):
        for modification in ({"expired": True}, {"created_at": "2026-12-06T10:00:00Z"}):
            with self.subTest(modification=modification):
                replay = Replay()
                listing = replay.port.json(list_url(RELEASE))["artifacts"]
                for row_value in listing:
                    if row_value["id"] == 88:
                        row_value.update(modification)
                replay.list_artifacts(RELEASE, listing)
                facts = replay.observe()
                self.assertIn(f"marker-artifact-{'unavailable' if 'expired' in modification else 'invalid'}",
                              facts["problems"])
                self.assertEqual(verifier.State.UNKNOWN, facts["publication_started"])
                self.assertEqual(verifier.State.PRESENT, facts["publisher"]["state"])

    def test_producer_step_failure_does_not_authenticate_marker(self):
        replay = Replay()
        url = run_url(RELEASE) + "/jobs?per_page=100"
        jobs = replay.port.json(url)
        publisher_job = next(item for item in jobs["jobs"] if item["name"] == verifier.PUBLISHER_JOB)
        publisher_job["steps"][0]["conclusion"] = "failure"
        replay.port.set(url, jobs)
        facts = replay.observe()
        self.assertIn("marker-artifact-invalid", facts["problems"])
        self.assertEqual(verifier.State.UNKNOWN, facts["publication_started"])

    def test_modified_assets_and_mutable_release_fail_with_typed_facts(self):
        replay = Replay()
        replay.external_present(mutable=True, changed_asset=True)
        facts = replay.observe()
        self.assertIn("github-release-invalid", facts["problems"])
        self.assertIn("asset-bytes-invalid", facts["problems"])
        self.assertFalse(facts["github_release"]["immutable"])
        self.assertFalse(facts["assets"][0]["matches_original"])
        self.assertEqual(verifier.State.PRESENT, facts["external_effects"])

    def test_stale_closure_never_fetches_release_evidence(self):
        for change in ("duplicate", "stale-digest", "claims-reusable", "stale-action"):
            with self.subTest(change=change):
                replay = Replay()
                if change == "duplicate":
                    replay.stage_policy["evaluator_authorizations"]["post_release"].append(replay.stage_row)
                elif change == "stale-digest":
                    replay.stage_row["closure_digest"] = "1" * 64
                elif change == "claims-reusable":
                    replay.stage_row["reusable"] = {}
                else:
                    replay.object(BUILDS_REPO, VERIFIER_PIN, verifier.ACTION_PATH, b"changed pinned blob")
                replay.object(FRONT, VERIFIER_BASE, verifier.POLICY_PATH, data(replay.stage_policy))
                facts = replay.observe()
                self.assertEqual(["verification-policy-invalid"], facts["problems"])
                self.assertNotIn(run_url(RELEASE), {url for _, url, *_ in replay.port.recorded})

    def test_replay_uses_event_before_not_head_first_parent_and_never_promotes_release_rerun(self):
        replay = Replay()
        before = "a4" * 20
        replay.stage = verifier.Verification(VERIFY, "push", VERIFIER_PIN, before)
        replay.release = Coordinate(RELEASE.run_id, 2, CANDIDATE)
        replay.run(VERIFY, verifier.STAGE_WORKFLOW, "push", status="in_progress", conclusion=None)
        replay.run(replay.release, descriptor.FRONTCOMPOSER_RELEASE_WORKFLOW, "workflow_dispatch")
        replay.object(FRONT, before, verifier.POLICY_PATH, data(replay.stage_policy))
        replay.compare(FRONT, before, VERIFIER_HEAD, files=[{"filename": verifier.REPLAY_PATH, "status": "modified"}])
        replay.object(FRONT, VERIFIER_HEAD, verifier.REPLAY_PATH, data({
            "schema": "hexalith.release-evidence-recovery.v1", "upstream_run_id": RELEASE.run_id,
            "upstream_run_attempt": 2, "expected_head_sha": CANDIDATE, "reason": "retained original attempt",
        }))
        replay.record_jobs(publisher="skipped", builder="skipped")
        replay.list_artifacts(replay.release, [])
        facts = replay.observe()
        self.assertIn("release-rerun-ineligible", facts["problems"])
        self.assertEqual(before, facts["verification"]["policy"]["commit"])
        self.assertEqual(2, facts["release"]["run"]["run_attempt"])

    def test_package_signature_and_candidate_body_negative_controls(self):
        signed = SIGNED.read_bytes()
        self.assertEqual(SIGNED_SHA, digest(signed))
        archive = repository_signature.members(signed)
        changed_name = next(name for name in archive if name.endswith(".cs"))
        changed = [(name, raw + b"// tampered" if name == changed_name else raw) for name, raw in archive.items()]
        tampered = zip_bytes(changed)
        with self.assertRaisesRegex(canonical.ContractError, "cryptographic signature verification failed"):
            repository_signature.verify(tampered, PACKAGE, VERSION)
        replay = Replay()
        replay.external_present(nuget=tampered)
        facts = replay.observe()
        self.assertIn("nuget-signature-invalid", facts["problems"])
        self.assertEqual(verifier.State.PRESENT, facts["packages"][0]["state"])
        self.assertIsNone(facts["packages"][0]["signer"])

    def test_action_reads_closed_runner_context_and_outputs_no_raw_provider_errors(self):
        replay = Replay()
        replay.port.set(run_url(VERIFY), PROVIDER_MESSAGE.encode(), status=503)
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        event = work / "event.json"
        event.write_bytes(data({"repository": {"full_name": SLUG}, "action": "completed", "workflow_run": {
            "id": RELEASE.run_id, "run_attempt": RELEASE.run_attempt, "head_sha": CANDIDATE, "status": "completed",
        }}))
        output = work / "output"
        env = {
            "GITHUB_SERVER_URL": "https://github.com", "GITHUB_API_URL": "https://api.github.com",
            "GITHUB_REPOSITORY": SLUG, "GITHUB_WORKFLOW_REF": f"{SLUG}/{verifier.STAGE_WORKFLOW}@refs/heads/main",
            "GITHUB_REF": "refs/heads/main", "GITHUB_WORKFLOW_SHA": VERIFIER_HEAD, "GITHUB_SHA": VERIFIER_HEAD,
            "VERIFIER_ACTION_REPOSITORY": "Hexalith/Hexalith.Builds", "VERIFIER_ACTION_REF": VERIFIER_PIN,
            "RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_OS": "Linux",
            "GITHUB_RUN_ID": str(VERIFY.run_id), "GITHUB_RUN_ATTEMPT": str(VERIFY.run_attempt),
            "VERIFIER_RELEASE_COORDINATES": data({"run_id": RELEASE.run_id, "run_attempt": RELEASE.run_attempt,
                                                 "head_sha": CANDIDATE}).decode(),
            "VERIFIER_GITHUB_TOKEN": TOKEN, "GITHUB_EVENT_PATH": str(event), "GITHUB_OUTPUT": str(output),
            "GITHUB_EVENT_NAME": "workflow_run",
        }
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
                post_release_action, "NetworkReads", return_value=replay.port):
            self.assertEqual(1, post_release_action.main())
        line, = output.read_text().splitlines()
        self.assertEqual(["verification-policy-unavailable"], json.loads(line.removeprefix("facts="))["problems"])
        self.assertNotIn(TOKEN, line)
        self.assertNotIn(PROVIDER_MESSAGE, line)
        env["VERIFIER_RELEASE_COORDINATES"] = env["VERIFIER_RELEASE_COORDINATES"].replace(CANDIDATE, OTHER)
        with self.assertRaises(canonical.ContractError):
            post_release_action._contexts(env)


if __name__ == "__main__":
    unittest.main()
