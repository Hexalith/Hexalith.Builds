"""Offline behavior of the fixed publication roles and the exact AD-17 seal."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

from test_split_publication import (
    BASE, BUILDS, CANDIDATE, OTHER, ROOT, canonical, ci_run_coordinate,
    compliant_production_env, empty_graph, policy_projection, provenance, quality_run,
)

import archive_scan
import attestation
import cryptographic_attestation
import descriptor
import handoff
import manifest
import protected_publisher as fixed
import publication


NOW = "2026-12-06T12:00:00Z"
GOLDEN = Path(__file__).parent / "fixtures" / "protected-publisher-v4.json"
GOLDEN_SEAL = "ee5d08d5d70e5972fd8af4c7fc610da3faa4e423a8e53bd3a8a9a4f114f36360"
SLUG = cryptographic_attestation.FRONTCOMPOSER_SLUG
GITHUB = f"https://api.github.com/repos/{SLUG}"
UPLOAD = f"https://uploads.github.com/repos/{SLUG}/releases/77/assets"
CONTENT = "https://api.nuget.org/v3-flatcontainer"
PUSH = "https://www.nuget.org/api/v2/package"


def zip_bytes(members):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, payload in members:
            archive.writestr(zipfile.ZipInfo(name), payload)
    return buffer.getvalue()


def demo_package(payload):
    return zip_bytes([
        ("Demo.nuspec", b"<package><metadata><id>Demo</id><version>1.2.3</version></metadata></package>"),
        ("lib/net11.0/demo.dll", payload),
    ])


class Objects:
    def __init__(self, trace):
        self.trace = trace

    def blob(self, repository, commit, path, limit):
        raise FileNotFoundError(path)

    def ls_tree(self, repository, commit):
        self.trace.append("reconstruct graph")
        return []


class ProductTransport(publication.Transport):
    def __init__(self, trace, *, collision=None, failure=None):
        self.trace = trace
        self.collision = collision
        self.failure = failure
        self.writes = []
        self.original = None
        self.draft_response = {"id": 77, "upload_url": UPLOAD + "{?name,label}"}

    def request(self, method, url, headers, body):
        status, response = 200, b""
        if method in {"POST", "PUT", "PATCH"}:
            self.writes.append((method, url, body))
            if self.failure is not None and (method, url) == ("POST", f"{GITHUB}/releases"):
                raise self.failure
        if url == f"{GITHUB}/git/ref/tags/v1.2.3":
            if self.original is None:
                self.trace.append("check tag")
                status = 200 if self.collision == "tag" else 404
            else:
                self.trace.append("verify tag")
                response = canonical.canonical_bytes({"object": {"sha": CANDIDATE}})
        elif url == f"{GITHUB}/releases/tags/v1.2.3":
            self.trace.append("check release")
            status = 200 if self.collision == "release" else 404
        elif url == f"{GITHUB}/releases?per_page=100&page=1":
            self.trace.append("check draft releases")
            response = canonical.canonical_bytes([{"tag_name": "v1.2.3", "draft": True}] if self.collision == "draft" else [])
        elif url == publication.NUGET_INDEX:
            self.trace.append("get NuGet index")
            response = canonical.canonical_bytes({"resources": [
                {"@type": "PackagePublish/2.0.0", "@id": PUSH},
                {"@type": "PackageBaseAddress/3.0.0", "@id": CONTENT},
            ]})
        elif url == f"{CONTENT}/demo/1.2.3/demo.1.2.3.nupkg":
            if self.original is None:
                self.trace.append("check NuGet")
                status = 200 if self.collision == "nuget" else 404
            else:
                self.trace.append("verify NuGet")
                payloads = [(row.name, row.payload) for row in archive_scan.scan_archive(self.original)]
                response = zip_bytes([*payloads, (".signature.p7s", b"repository-signature")])
        elif (method, url) == ("POST", f"{GITHUB}/releases"):
            self.trace.append("create GitHub draft")
            status, response = 201, canonical.canonical_bytes(self.draft_response)
        elif method == "POST" and url.startswith(UPLOAD + "?name="):
            self.trace.append("upload " + url.split("=", 1)[1])
            status = 201
        elif (method, url) == ("PUT", PUSH):
            self.trace.append("push exact NuGet package")
            self.original = body
            status = 201
            assert headers["X-NuGet-ApiKey"] == "offline-only"
        elif (method, url) == ("PATCH", f"{GITHUB}/releases/77"):
            self.trace.append("publish GitHub draft")
        else:
            raise AssertionError((method, url))
        return publication.Response(status, {}, response)


class Scenario:
    def __init__(self, *, capability="supported"):
        self.trace = []
        self.run = fixed.ReleaseRun(CANDIDATE, 40, 1)
        self.environment = {
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_REPOSITORY": SLUG,
            "GITHUB_WORKFLOW_REF": manifest.FRONTCOMPOSER_WORKFLOW_REF,
            "GITHUB_REF": attestation.MAIN_REF,
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_SHA": CANDIDATE,
            "GITHUB_RUN_ID": "40",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_ACTOR": "dispatcher",
            "GITHUB_TRIGGERING_ACTOR": "dispatcher",
        }
        definition = provenance(same_repository=True)["release"]
        self.evaluator = {
            "caller": definition["caller"],
            "reusable": definition["reusable"],
            "actions": [
                {
                    "path": f"Github/{role}/action.yml",
                    "blob_sha256": canonical.sha256_bytes((ROOT.parent / role / "action.yml").read_bytes()),
                    "repository": descriptor.BUILDS_REPOSITORY,
                    "commit": BUILDS,
                }
                for role in ("emit-release-handoff", "publish-domain-release", "verify-publication-candidate")
            ],
        }
        closure = {
            "stage": "release", **self.evaluator,
            "caller": {key: value for key, value in self.evaluator["caller"].items() if key != "commit"},
            "reusable": {**self.evaluator["reusable"], "commit": OTHER},
        }
        self.policy = {
            "attestation_capability": capability,
            "release_package_ids": ["Demo"],
            "release_owner_logins": ["release-owner"],
            "nuget_user": "release-publisher",
            "trusted_identities": [{"identity": descriptor.FRONTCOMPOSER_REPOSITORY}],
            "release_implementation_action_paths": [item["path"] for item in self.evaluator["actions"]],
            "evaluator_authorizations": {"release": [{**closure, "closure_digest": canonical.canonical_digest(closure)}]},
        }
        self.evaluator["definition_digest"] = canonical.canonical_digest(self.evaluator)
        policy_raw = canonical.canonical_bytes(self.policy)
        self.policy_projection = {**policy_projection(), "sha256": canonical.sha256_bytes(policy_raw)}
        self.ci_run = ci_run_coordinate()
        ci_eval = {
            "caller": {**self.evaluator["caller"], "workflow_path": ".github/workflows/ci.yml"},
            "reusable": {**self.evaluator["reusable"], "repository": descriptor.BUILDS_REPOSITORY,
                         "workflow_path": descriptor.BUILDS_CI_WORKFLOW, "commit": BUILDS},
            "actions": [],
        }
        ci_eval["definition_digest"] = canonical.canonical_digest(ci_eval)
        self.ci_raw = (json.dumps({
            "schema": handoff.CI_HANDOFF_SCHEMA,
            "run": {**self.ci_run, "candidate": CANDIDATE, "event": "push", "branch": "main"},
            "revisions": {"base": BASE, "candidate": CANDIDATE, "merge_base": None},
            "evaluator": ci_eval,
            "dependency_policy": self.policy_projection,
            "dependency_graph": empty_graph(),
        }, indent=2) + "\n").replace("\n", "\r\n").encode()
        evidences = {key: f"evidence/{key}.txt" for key in descriptor.EVIDENCE_FILE_ROLES}
        self.members = {
            "packages/Demo.1.2.3.nupkg": demo_package(b"exact"),
            "packages/Demo.1.2.3.snupkg": demo_package(b"symbol-data"),
            "release-notes.md": b"Exact original notes.\r\n",
            **{path: f"{key}\n".encode() for key, path in evidences.items()},
        }
        self.descriptor = {
            "schema": descriptor.DESCRIPTOR_SCHEMA,
            "release_run": self.run.coordinate(),
            "ci_run": self.ci_run,
            "quality_run": quality_run(),
            "candidate": CANDIDATE,
            "ci_handoff_sha256": canonical.sha256_bytes(self.ci_raw),
            "dependency_policy": self.policy_projection,
            "evaluator": self.evaluator,
            "release_plan": {"version": "1.2.3", "tag": "v1.2.3", "release_name": "demo", "release_notes_path": "release-notes.md"},
            "evidence_files": evidences,
            "files": [
                {
                    "path": path,
                    "asset_name": None if path == "release-notes.md" else Path(path).name,
                    "role": ("package" if path.endswith(".nupkg") else "symbol" if path.endswith(".snupkg")
                             else "release-metadata" if path == "release-notes.md" else "evidence"),
                    "sha256": canonical.sha256_bytes(data),
                    "size": len(data),
                } for path, data in sorted(self.members.items())
            ],
        }
        self.archive = self.make_archive()
        self.candidate_inputs = {
            "archive": self.archive, "archive_sha256": canonical.sha256_bytes(self.archive),
            "ci_raw": self.ci_raw, "ci_sha256": canonical.sha256_bytes(self.ci_raw),
            "ci_run": self.ci_run, "quality_run": quality_run(),
            "policy_projection": self.policy_projection, "policy_raw": policy_raw,
        }
        env, policies = compliant_production_env()
        self.fingerprints = {path: hashlib.sha256(path.encode()).hexdigest() for path in canonical.RELEASE_DEFINITION_FILES}
        self.fingerprints[descriptor.FRONTCOMPOSER_RELEASE_WORKFLOW] = definition["caller"]["blob_sha256"]
        self.fingerprints[descriptor.FRONTCOMPOSER_PUBLISH_WORKFLOW] = definition["reusable"]["blob_sha256"]
        self.approvals = {
            "release_run": self.run.coordinate(),
            "environment_response": env,
            "branch_policies": policies,
            "approvals": [{"state": "approved", "user": {"login": "release-owner", "id": 11},
                           "environments": [{"name": "production", "id": 5}]}],
            "workflow_nuget_user": "release-publisher",
        }
        self.artifacts = [{"name": "publication-candidate-40-1"}]
        self.transport = ProductTransport(self.trace)
        self.terminal = None
        self.terminal_failure = None
        self.marker_failure = None
        self.marker = None
        self.bad_receipt = None
        self.bundle = b'{"test":"offline verifier boundary"}\r\n'
        self.fallback = None
        self.exchange_mutates_inputs = False

    def make_archive(self):
        return zip_bytes([*sorted(self.members.items()), (fixed.DESCRIPTOR_NAME, canonical.canonical_bytes(self.descriptor))])

    def event(self, name, value):
        self.trace.append(name)
        return value

    def exchange(self, user):
        self.trace.append("exchange")
        assert user == "release-publisher"
        if self.exchange_mutates_inputs:
            self.candidate_inputs["archive"] = b"changed after verification"
            self.candidate_inputs["ci_raw"] = b"changed after verification"
            self.bundle = b"changed after verification"
        return "offline-only"

    def upload(self, name, marker):
        self.trace.append("upload run-bound marker")
        self.marker = marker
        if self.marker_failure is not None:
            raise self.marker_failure
        receipt = {
            "release_run": self.run.coordinate(), "name": name, "artifact_id": 88,
            "archive_sha256": canonical.sha256_bytes(zip_bytes([(fixed.MARKER_NAME, marker)])),
            "marker_sha256": canonical.sha256_bytes(marker),
        }
        if self.bad_receipt is not None:
            receipt.update(self.bad_receipt)
        self.trace.append("receive marker acknowledgment")
        return fixed.MarkerReceipt(**receipt)

    def result(self, name, files):
        self.trace.append("retain terminal evidence")
        assert name == self.run.artifact_name("release-publisher-evidence")
        if self.terminal_failure is not None:
            raise self.terminal_failure
        self.terminal = dict(files)

    def invoke(self, *, gate="true", reject_bundle=False):
        def verify_bundle(raw, document, workflow, **kwargs):
            self.trace.append("verify exact attestation")
            assert raw == self.bundle
            assert document["candidate"] == CANDIDATE
            assert workflow["ci"]["evidence_sha256"] == canonical.sha256_bytes(self.ci_raw)
            assert kwargs["release_package_ids"] == ["Demo"]
            if reject_bundle:
                raise canonical.ContractError("bundle denied")

        seal = manifest.seal_manifest

        def seal_record(**kwargs):
            self.trace.append("seal v4")
            return seal(**kwargs)

        verify = manifest.verify_manifest

        def verify_record(*args):
            return self.event("verify v4", verify(*args))

        classify = publication.classify

        def authorize(state):
            return self.event("authorize", classify(state))

        with (
            mock.patch.object(cryptographic_attestation, "verify_frontcomposer_attestation", side_effect=verify_bundle),
            mock.patch.object(manifest, "seal_manifest", side_effect=seal_record),
            mock.patch.object(manifest, "verify_manifest", side_effect=verify_record),
            mock.patch.object(publication, "classify", side_effect=authorize),
        ):
            return fixed.publish_domain_release(
                run=self.run,
                read_candidate=lambda: self.event("read exact inputs", self.candidate_inputs),
                publish_gate=gate,
                builds_execution_sha=BUILDS,
                read_approvals=lambda: self.event("read approvals", self.approvals),
                read_authorization=lambda: self.event("read attestation", (self.bundle, self.fallback)),
                definition_fingerprints=lambda: self.event("read definition", self.fingerprints),
                environment=self.environment,
                token="offline-github-token",
                now=lambda: NOW,
                ports=fixed.PublisherPorts(
                    object_reader=Objects(self.trace),
                    list_run_artifacts=lambda _run: self.event("check run artifacts", self.artifacts),
                    exchange=self.exchange,
                    transport=self.transport,
                    upload_marker=self.upload,
                    terminal=self.result,
                ),
            )

    def add_fallback(self):
        self.bundle = None
        snapshot = fixed.verify_publication_candidate(run=self.run, **self.candidate_inputs)
        workflow = fixed._provenance(snapshot, self.evaluator, BUILDS)
        fingerprint = attestation.fallback_digest(
            {**{key: self.fingerprints[key] for key in canonical.FALLBACK_INVALIDATION_FILES},
             "helper_version": hashlib.sha256(attestation.HELPER_VERSION.encode("utf-8")).hexdigest()},
            self.fingerprints["eng/release-package-inventory.json"],
            empty_graph()["graph_digest"],
            self.policy_projection["sha256"],
            workflow["definition_digest"],
        )
        request = canonical.canonical_bytes({
            "schema": attestation.FALLBACK_REQUEST_SCHEMA, "candidate": CANDIDATE,
            "ci_run": self.ci_run, "reason": "github-attestations-unavailable",
            "requested_by": "dispatcher", "created_at": "2026-12-06T11:00:00Z", "expires_at": "2026-12-06T13:00:00Z",
            "fingerprints_sha256": fingerprint,
            "authority": {"policy_commit": BASE, "policy_sha256": self.policy_projection["sha256"]},
        })
        self.fallback = {
            "http_date": "Sun, 06 Dec 2026 12:00:00 GMT",
            "encoded_request": base64.urlsafe_b64encode(request).rstrip(b"=").decode(),
        }
        self.approvals["approvals"][0]["comment"] = f"hexalith-attestation-fallback-v1:{canonical.sha256_bytes(request)}:40:1"

    def handoff_input(self, result):
        return {
            "release_run": self.run.coordinate(),
            "job_results": dict.fromkeys(handoff.RELEASE_DIRECT_JOBS, "success"),
            "quality_run": quality_run(),
            "ci_handoff": {**self.ci_run, "evidence_sha256": canonical.sha256_bytes(self.ci_raw)},
            "candidate": CANDIDATE,
            "dependency_policy": self.policy_projection,
            "publication_candidate": {
                "artifact_name": "publication-candidate-40-1", "artifact_id": 86, "run_id": 40, "run_attempt": 1,
                "archive_sha256": canonical.sha256_bytes(self.archive),
                "descriptor_sha256": canonical.canonical_digest(self.descriptor),
            },
            "publication_started_artifact": {
                "artifact_name": "publication-started-40-1", "artifact_id": 88,
                "archive_sha256": canonical.sha256_bytes(self.marker_archive),
            },
            "publisher_evidence": {
                "artifact_name": "release-publisher-evidence-40-1", "artifact_id": 89, "run_id": 40, "run_attempt": 1,
                "archive_sha256": canonical.sha256_bytes(zip_bytes(sorted(self.terminal.items()))),
                "result_sha256": canonical.sha256_bytes(self.terminal[fixed.RESULT_NAME]),
            },
            "release": {
                "mode": "split-publication-v1", "version": "1.2.3", "tag": "v1.2.3",
                "github_release_id": result["github_release_id"], "publication_started": result["publication_started"],
                "published": result["published"], "publish_gate_variable": "true",
            },
            **{key: result[key] for key in ("prepublication_denial", "manifest", "attestation", "assets")},
            "evaluator": self.evaluator,
        }

    @property
    def marker_archive(self):
        return zip_bytes([(fixed.MARKER_NAME, self.marker)])

    def emit(self, document, **overrides):
        args = {
            "release_run": self.run.coordinate(), "candidate": CANDIDATE, "ci_run": self.ci_run,
            "ci_raw": self.ci_raw, "ci_sha256": canonical.sha256_bytes(self.ci_raw), "ci_absence": None,
        }
        args.update(overrides)
        return handoff.emit_authenticated_handoff(document, **args)


class ProtectedPublisherTests(unittest.TestCase):
    def run_fixed_entry_point(self, scenario, role, files, extra_environment=None):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runner_temp = root / "runner"
        runner_temp.mkdir()
        env = {
            **os.environ,
            **scenario.environment,
            "GITHUB_WORKSPACE": str(root),
            "GITHUB_OUTPUT": str(root / "outputs"),
            "RUNNER_TEMP": str(runner_temp),
            **(extra_environment or {}),
        }
        for key, raw in files.items():
            path = root / key
            path.write_bytes(raw)
            env[key] = str(path)
        call = subprocess.run(
            [sys.executable, "-IB", str(ROOT / "protected_action.py"), role],
            env=env, cwd=root, capture_output=True, text=True, timeout=10,
        )
        output = root / "outputs"
        values = dict(line.split("=", 1) for line in output.read_text().splitlines()) if output.exists() else {}
        return call, values

    def test_fixed_publisher_entry_point_refuses_gate_before_any_credentials(self):
        scenario = Scenario()
        call, values = self.run_fixed_entry_point(scenario, "prepare", {}, {"FIXED_PUBLICATION_GATE": "TRUE"})
        self.assertEqual(1, call.returncode)
        self.assertIn("gate is not exactly true", call.stderr)
        self.assertEqual({"state"}, set(values))
        result = json.loads((Path(values["state"]) / fixed.RESULT_NAME).read_bytes())
        self.assertFalse(result["publication_started"])
        self.assertFalse(result["published"])

    def test_fixed_handoff_entry_point_copies_original_ci_bytes(self):
        scenario = Scenario()
        result = scenario.invoke()
        files = {
            "FIXED_HANDOFF": canonical.canonical_bytes(scenario.handoff_input(result)),
            "FIXED_CI_COORDINATES": canonical.canonical_bytes({
                "ci_run": scenario.ci_run, "ci_sha256": canonical.sha256_bytes(scenario.ci_raw), "ci_absence": None,
            }),
            "FIXED_CI": scenario.ci_raw,
            "FIXED_PUBLISHER_RESULT": scenario.terminal[fixed.RESULT_NAME],
            "FIXED_MARKER": scenario.marker_archive,
        }
        artifact_names = ["publication-candidate-40-1", "publication-started-40-1", "release-publisher-evidence-40-1"]
        listing = {
            "release_run": scenario.run.coordinate(), "artifacts": [{"name": name} for name in artifact_names],
        }
        call, values = self.run_fixed_entry_point(
            scenario, "emit", {**files, "FIXED_RELEASE_ARTIFACTS": canonical.canonical_bytes(listing)}
        )
        self.assertEqual(0, call.returncode, call.stderr)
        self.assertEqual("release-verification-handoff-40-1", values["artifact-name"])
        directory = Path(values["artifact-path"])
        self.assertEqual([fixed.CI_NAME, "release-verification-handoff.json"], sorted(path.name for path in directory.iterdir()))
        self.assertEqual(scenario.ci_raw, (directory / fixed.CI_NAME).read_bytes())
        for issue, bad_listing in (
            ("pre-squatted", {**listing, "artifacts": [*listing["artifacts"], {"name": "release-verification-handoff-40-1"}]}),
            ("unexpected", {**listing, "artifacts": [*listing["artifacts"], {"name": "publication-started-40-2"}]}),
            ("duplicate", {**listing, "artifacts": [*listing["artifacts"], listing["artifacts"][0]]}),
            ("does not bind", {**listing, "release_run": {**scenario.run.coordinate(), "run_attempt": 2}}),
        ):
            with self.subTest(issue=issue):
                call, values = self.run_fixed_entry_point(
                    scenario, "emit", {**files, "FIXED_RELEASE_ARTIFACTS": canonical.canonical_bytes(bad_listing)}
                )
                self.assertEqual(1, call.returncode)
                self.assertIn(issue, call.stderr)
                self.assertEqual({}, values)

    def test_exact_order_and_only_original_bytes_reach_product_writer(self):
        scenario = Scenario()
        original_auth = scenario.bundle
        scenario.exchange_mutates_inputs = True
        result = scenario.invoke()
        assets = {
            row["asset_name"]: scenario.members[row["path"]]
            for row in scenario.descriptor["files"] if row["asset_name"] is not None
        }
        assets.update({
            "publication-candidate-40-1.zip": scenario.archive,
            fixed.CI_NAME: scenario.ci_raw,
            fixed.DESCRIPTOR_NAME: canonical.canonical_bytes(scenario.descriptor),
            manifest.MANIFEST_PATH: scenario.terminal[manifest.MANIFEST_PATH],
            manifest.ATTESTED_BUNDLE: original_auth,
        })
        self.assertEqual([
            "read exact inputs", "read definition", "read approvals", "check run artifacts", "reconstruct graph",
            "read attestation", "verify exact attestation", "seal v4", "verify v4", "verify v4", "authorize", "exchange",
            "check tag", "check release", "check draft releases", "get NuGet index", "check NuGet",
            "upload run-bound marker", "receive marker acknowledgment", "create GitHub draft",
            *(f"upload {name}" for name in sorted(assets)),
            "push exact NuGet package", "verify NuGet", "publish GitHub draft", "verify tag", "retain terminal evidence",
        ], scenario.trace)
        for method, url, payload in scenario.transport.writes:
            if method == "POST" and url.startswith(UPLOAD):
                self.assertEqual(assets[url.split("=", 1)[1]], payload)
            elif method == "POST":
                self.assertEqual("Exact original notes.\r\n", json.loads(payload)["body"])
        self.assertEqual(scenario.members["packages/Demo.1.2.3.nupkg"], scenario.transport.original)
        self.assertTrue(result["publication_started"])
        self.assertTrue(result["published"])
        self.assertEqual(77, result["github_release_id"])
        self.assertEqual(canonical.canonical_bytes(result), scenario.terminal[fixed.RESULT_NAME])
        self.assertEqual({manifest.MANIFEST_PATH, manifest.ATTESTED_BUNDLE, fixed.RESULT_NAME}, set(scenario.terminal))
        self.assertEqual(scenario.run.coordinate(), json.loads(scenario.marker)["release_run"])
        policy_reusable = scenario.policy["evaluator_authorizations"]["release"][0]["reusable"]
        runtime_reusable = json.loads(assets[manifest.MANIFEST_PATH])["workflow_provenance"]["release"]["reusable"]
        self.assertEqual(OTHER, policy_reusable["commit"])
        self.assertEqual(CANDIDATE, runtime_reusable["commit"])
        self.assertEqual(policy_reusable["blob_sha256"], runtime_reusable["blob_sha256"])

    def test_early_denial_and_replay_never_exchange_or_write(self):
        for case in ("gate", "archive", "mutable archive", "ci bytes", "ci run", "policy", "approval", "attestation", "rerun", "squatting"):
            with self.subTest(case=case):
                scenario = Scenario()
                gate = "TRUE" if case == "gate" else "true"
                if case == "archive":
                    scenario.candidate_inputs["archive"] += b"x"
                if case == "mutable archive":
                    scenario.candidate_inputs["archive"] = bytearray(scenario.archive)
                if case == "ci bytes":
                    scenario.candidate_inputs["ci_raw"] += b"x"
                if case == "ci run":
                    scenario.candidate_inputs["ci_run"] = {**scenario.ci_run, "run_id": 100}
                if case == "policy":
                    scenario.candidate_inputs["policy_raw"] += b" "
                if case == "approval":
                    scenario.approvals["approvals"][0]["user"]["login"] = "stranger"
                if case == "rerun":
                    scenario.run = fixed.ReleaseRun(CANDIDATE, 40, 2)
                if case == "squatting":
                    scenario.artifacts.append({"name": "publication-started-40-1"})
                with self.assertRaises(canonical.ContractError):
                    scenario.invoke(gate=gate, reject_bundle=case == "attestation")
                self.assertNotIn("exchange", scenario.trace)
                self.assertEqual([], scenario.transport.writes)
                self.assertFalse(json.loads(scenario.terminal[fixed.RESULT_NAME])["published"])

    def test_unmodified_run_cannot_replay_after_acknowledged_marker(self):
        scenario = Scenario()
        scenario.invoke()
        self.assertIsNotNone(scenario.marker)
        scenario.artifacts.append({"name": "publication-started-40-1"})
        prior_writes = list(scenario.transport.writes)
        scenario.trace.clear()
        with self.assertRaisesRegex(canonical.ContractError, "pre-squatted"):
            scenario.invoke()
        self.assertNotIn("exchange", scenario.trace)
        self.assertEqual(prior_writes, scenario.transport.writes)

    def test_collisions_and_invalid_marker_receipts_block_all_product_writes(self):
        for case in ("tag", "release", "nuget", "upload failure", "wrong attempt", "wrong payload", "invalid ID", "boolean attempt"):
            with self.subTest(case=case):
                scenario = Scenario()
                if case in {"tag", "release", "nuget"}:
                    scenario.transport.collision = case
                elif case == "upload failure":
                    scenario.marker_failure = OSError("upload unavailable")
                elif case == "wrong attempt":
                    scenario.bad_receipt = {"release_run": {**scenario.run.coordinate(), "run_attempt": 2}}
                elif case == "wrong payload":
                    scenario.bad_receipt = {"marker_sha256": "0" * 64}
                elif case == "boolean attempt":
                    scenario.bad_receipt = {"release_run": {**scenario.run.coordinate(), "run_attempt": True}}
                else:
                    scenario.bad_receipt = {"artifact_id": 0}
                with self.assertRaises((canonical.ContractError, OSError)):
                    scenario.invoke()
                self.assertIn("exchange", scenario.trace)
                self.assertEqual([], scenario.transport.writes)
                terminal = json.loads(scenario.terminal[fixed.RESULT_NAME])
                self.assertFalse(terminal["publication_started"])
                self.assertFalse(terminal["published"])
                self.assertIn(manifest.MANIFEST_PATH, scenario.terminal)
                self.assertIn(manifest.ATTESTED_BUNDLE, scenario.terminal)

    def test_writer_and_sink_failure_keep_original_exception(self):
        for sink_fails in (False, True):
            with self.subTest(sink_fails=sink_fails):
                scenario = Scenario()
                failure = OSError("original writer failure")
                scenario.transport.failure = failure
                if sink_fails:
                    scenario.terminal_failure = OSError("terminal evidence unavailable")
                with self.assertRaises(OSError) as caught:
                    scenario.invoke()
                self.assertIs(failure, caught.exception)
                self.assertIn("receive marker acknowledgment", scenario.trace)
                self.assertEqual("retain terminal evidence", scenario.trace[-1])
                if sink_fails:
                    self.assertIn("Terminal publisher evidence sink also failed.", failure.__notes__)
                else:
                    terminal = json.loads(scenario.terminal[fixed.RESULT_NAME])
                    self.assertTrue(terminal["publication_started"])
                    self.assertFalse(terminal["published"])
                    self.assertIsNone(terminal["prepublication_denial"])
                    self.assertIn(manifest.MANIFEST_PATH, scenario.terminal)
                    self.assertIn(manifest.ATTESTED_BUNDLE, scenario.terminal)

    def test_bad_or_missing_draft_upload_url_keeps_observed_release_id(self):
        for draft_response in ({"id": 77}, {"id": 77, "upload_url": "https://uploads.github.com/wrong/releases/99/assets"}):
            with self.subTest(draft_response=draft_response):
                scenario = Scenario()
                scenario.transport.draft_response = draft_response
                with self.assertRaisesRegex(canonical.ContractError, "upload URL"):
                    scenario.invoke()
                self.assertEqual([("POST", f"{GITHUB}/releases")], [
                    (method, url) for method, url, _ in scenario.transport.writes
                ])
                terminal = json.loads(scenario.terminal[fixed.RESULT_NAME])
                self.assertEqual(77, terminal["github_release_id"])
                self.assertTrue(terminal["publication_started"])
                self.assertFalse(terminal["published"])

    def test_fallback_is_authorized_from_prior_base_not_caller_capability(self):
        for capability in ("unsupported", "supported"):
            with self.subTest(capability=capability):
                scenario = Scenario(capability=capability)
                scenario.add_fallback()
                if capability == "unsupported":
                    result = scenario.invoke()
                    self.assertTrue(result["published"])
                    self.assertEqual("approved-unsupported", result["attestation"]["status"])
                    self.assertEqual(scenario.run.coordinate(), json.loads(
                        scenario.terminal[manifest.FALLBACK_RECORD]
                    )["release_run"])
                else:
                    with self.assertRaisesRegex(canonical.ContractError, "fallback is unavailable"):
                        scenario.invoke()
                    self.assertNotIn("exchange", scenario.trace)
                    self.assertEqual([], scenario.transport.writes)

    def test_v4_seal_is_literal_and_bytes_match_golden(self):
        scenario = Scenario()
        scenario.invoke()
        produced = scenario.terminal[manifest.MANIFEST_PATH]
        doc = json.loads(produced)
        seal = doc.pop("seal")
        independent_body = json.dumps(doc, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")
        helper_file = ROOT.parent / "publish-domain-release" / "action.yml"
        independent_helper = json.dumps(
            {"Github/publish-domain-release/action.yml": hashlib.sha256(helper_file.read_bytes()).hexdigest()},
            sort_keys=True, separators=(",", ":"),
        ).encode("ascii")
        self.assertEqual(hashlib.sha256(independent_helper).hexdigest(), doc["helper_version"]["content_sha256"])
        self.assertEqual(GOLDEN_SEAL, hashlib.sha256(independent_body).hexdigest())
        self.assertEqual(GOLDEN_SEAL, seal["hash"])
        self.assertEqual(GOLDEN.read_bytes(), produced)

    def test_handoff_copies_ci_bytes_without_normalizing(self):
        scenario = Scenario()
        result = scenario.invoke()
        value = scenario.handoff_input(result)
        emitted = scenario.emit(value, marker_archive=scenario.marker_archive, publisher_raw=scenario.terminal[fixed.RESULT_NAME])
        self.assertEqual({"release-verification-handoff.json", fixed.CI_NAME}, set(emitted))
        self.assertEqual(scenario.ci_raw, emitted[fixed.CI_NAME])
        self.assertEqual(value["ci_handoff"], json.loads(emitted["release-verification-handoff.json"])["ci_handoff"])
        for wrong in ("ci projection", "release coordinate", "marker archive", "publisher evidence", "unexpected absence"):
            with self.subTest(wrong=wrong):
                changed = json.loads(json.dumps(value))
                marker, publisher, absence = scenario.marker_archive, scenario.terminal[fixed.RESULT_NAME], None
                if wrong == "ci projection":
                    changed["ci_handoff"]["run_attempt"] += 1
                if wrong == "release coordinate":
                    changed["publication_candidate"]["run_attempt"] += 1
                if wrong == "marker archive":
                    marker += b"x"
                if wrong == "publisher evidence":
                    publisher += b"x"
                if wrong == "unexpected absence":
                    absence = {"run": scenario.ci_run, "artifact_names": []}
                with self.assertRaises(canonical.ContractError):
                    scenario.emit(changed, marker_archive=marker, publisher_raw=publisher, ci_absence=absence)

    def test_handoff_keeps_acknowledged_marker_if_runner_died_before_terminal_result(self):
        scenario = Scenario()
        result = scenario.invoke()
        value = scenario.handoff_input(result)
        value["publisher_evidence"] = None
        value["release"].update(published=False, github_release_id=None)
        value.update(assets=[], attestation=None, manifest=None)
        output = scenario.emit(value, marker_archive=scenario.marker_archive)
        document = json.loads(output["release-verification-handoff.json"])
        self.assertTrue(document["release"]["publication_started"])
        self.assertFalse(document["release"]["published"])
        self.assertIsNone(document["publisher_evidence"])

    def test_v3_candidate_coordinate_is_required_exactly_when_builder_succeeded(self):
        scenario = Scenario()
        result = scenario.invoke()
        for builder_result, strip_coordinate in (("success", True), ("failure", False), ("skipped", False)):
            with self.subTest(builder_result=builder_result):
                value = scenario.handoff_input(result)
                value["job_results"]["build-publication-candidate"] = builder_result
                if strip_coordinate:
                    value["publication_candidate"] = None
                with self.assertRaisesRegex(canonical.ContractError, "candidate builder succeeds"):
                    scenario.emit(
                        value, marker_archive=scenario.marker_archive, publisher_raw=scenario.terminal[fixed.RESULT_NAME]
                    )

    def test_handoff_defers_only_when_absence_is_verified_never_on_malformed_ci(self):
        scenario = Scenario()
        value = {
            "release_run": scenario.run.coordinate(), "candidate": CANDIDATE,
            "job_results": {**dict.fromkeys(handoff.RELEASE_DIRECT_JOBS, "skipped"), "verify-source": "failure"},
            "publish_gate_variable": None, "error": "CI artifact is absent from the authenticated attempt",
        }
        absence = {"run": scenario.ci_run, "head_sha": CANDIDATE, "artifact_names": []}
        emitted = scenario.emit(value, ci_raw=None, ci_sha256=None, ci_absence=absence)
        self.assertEqual({"release-verification-handoff.deferred.json"}, set(emitted))
        self.assertFalse(json.loads(next(iter(emitted.values())))["publication_started"])
        for overrides in (
            {"ci_raw": None, "ci_sha256": None, "ci_absence": None},
            {"ci_raw": None, "ci_sha256": None, "ci_absence": {**absence, "artifact_names": ["dependency-release-handoff-9-1"]}},
            {"ci_raw": None, "ci_sha256": None, "ci_absence": {**absence, "run": {**scenario.ci_run, "run_attempt": 2}}},
            {"ci_raw": None, "ci_sha256": None, "ci_absence": {**absence, "head_sha": OTHER}},
            {"ci_raw": b"oops", "ci_sha256": canonical.sha256_bytes(b"oops")},
            {"ci_raw": None},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(canonical.ContractError):
                scenario.emit(value, **overrides)
        value["job_results"]["verify-source"] = "success"
        with self.assertRaisesRegex(canonical.ContractError, "deferred handoff requires"):
            scenario.emit(value, ci_raw=None, ci_sha256=None, ci_absence=absence)


if __name__ == "__main__":
    unittest.main()
