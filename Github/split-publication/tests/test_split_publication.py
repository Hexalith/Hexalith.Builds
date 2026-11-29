"""Contract tests for split-publication-v1 (reconciled to finalized 2026-11-29 spine 63d51e7f).

These tests prove the archive, descriptor, inner-package, 17-member manifest v4,
handoff v3, publisher artifacts, AD-18 pre-publication controls, anti-squatting,
HTTP Date fallback, Fulcio X.509/TUF attestation, and hostile-candidate boundaries
without a live GitHub or NuGet credential.
"""

from __future__ import annotations

import base64
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import archive_scan
import attestation
import canonical
import descriptor
import graph
import handoff
import manifest
import publication
import split_publication


CANDIDATE = "a" * 40
BASE = "b" * 40
BUILDS = "c" * 40
OTHER = "d" * 40
POLICY_SHA = "e" * 64
BLOB = "f" * 64
BUILDS_SIGNER = "https://github.com/Hexalith/Hexalith.Builds/.github/workflows/domain-release.yml"
FRONTCOMPOSER_SIGNER = "https://github.com/Hexalith/Hexalith.FrontComposer/.github/workflows/release-publish.yml"
FRONTCOMPOSER_CALLER = "https://github.com/Hexalith/Hexalith.FrontComposer/.github/workflows/release.yml"


def canonical_json(value):
    return canonical.parse_json(canonical.canonical_bytes(value), "test", max_bytes=1024 * 1024)


def make_nupkg(pkg_id: str, version: str = "1.2.3", *, include_signature: bool = False, dtd: bool = False, extra_data: bytes = b"exact") -> bytes:
    prefix = '<!DOCTYPE package [<!ENTITY xxe "bad">]>' if dtd else ""
    nuspec = (
        f'<?xml version="1.0" encoding="utf-8"?>{prefix}'
        '<package xmlns="http://schemas.microsoft.com/packaging/2013/05/nuspec.xsd">'
        f'<metadata><id>{pkg_id}</id><version>{version}</version>'
        '<authors>Hexalith</authors><description>Test</description></metadata></package>'
    ).encode("utf-8")
    entries = [(f"{pkg_id}.nuspec", nuspec), ("lib/net11.0/demo.dll", extra_data)]
    if include_signature:
        entries.append((".signature.p7s", b"pre-existing-signature"))
    return zip_bytes(entries)


def ci_run_coordinate():
    return {
        "repository": "github.com/hexalith/hexalith.frontcomposer",
        "workflow_path": ".github/workflows/ci.yml",
        "run_id": 9,
        "run_attempt": 1,
    }


def release_definition_fingerprints():
    return {path: "6" * 64 for path in canonical.RELEASE_DEFINITION_FILES}


def fallback_definition_fingerprints():
    return {
        **{path: "6" * 64 for path in canonical.FALLBACK_INVALIDATION_FILES},
        "helper_version": attestation.helper_version_digest(),
    }


def manifest_packages(*, attestation_status: str = "attested", version: str = "1.2.3", symbol: bool = True):
    return [
        {
            "package_id": "Demo",
            "version": version,
            "commit_sha": CANDIDATE,
            "artifact_path": f"packages/Demo.{version}.nupkg",
            "checksum": "4" * 64,
            "symbol_artifact": f"packages/Demo.{version}.snupkg" if symbol else None,
            "symbol_checksum": "5" * 64 if symbol else None,
            "sbom_component": "Demo",
            "attestation_status": attestation_status,
            "publish_status": "pending",
        }
    ]


def compliant_production_env(*, prevent_self_review: bool = False):
    env_response = {
        "id": 5,
        "name": "production",
        "can_admins_bypass": False,
        "protection_rules": [
            {"id": 1, "type": "branch_policy"},
            {
                "id": 2,
                "type": "required_reviewers",
                "prevent_self_review": prevent_self_review,
                "reviewers": [{"type": "User", "reviewer": {"id": 11, "login": "release-owner"}}],
            },
        ],
        "deployment_branch_policy": {
            "protected_branches": False,
            "custom_branch_policies": True,
        },
    }
    branch_policies = [{"id": 99, "name": "main", "type": "branch"}]
    return env_response, branch_policies


def evaluator(definition_actions=None):
    document = {
        "caller": {
            "repository": "github.com/hexalith/hexalith.frontcomposer",
            "workflow_path": ".github/workflows/release.yml",
            "commit": CANDIDATE,
            "blob_sha256": BLOB,
        },
        "reusable": {
            "repository": "github.com/hexalith/hexalith.builds",
            "workflow_path": ".github/workflows/domain-release.yml",
            "commit": BUILDS,
            "blob_sha256": POLICY_SHA,
        },
        "actions": definition_actions or [],
    }
    document["definition_digest"] = canonical.canonical_digest(document)
    return document


def empty_graph():
    material = {
        "schema": graph.GRAPH_SCHEMA,
        "root": {"repository": "github.com/hexalith/hexalith.frontcomposer", "commit": CANDIDATE},
        "edge_count": 0,
        "edges": [],
    }
    return {**material, "graph_digest": canonical.canonical_digest(material)}


def policy_projection():
    return {
        "schema": "hexalith.dependency-graph-policy.v1",
        "repository": "github.com/hexalith/hexalith.frontcomposer",
        "path": "eng/dependency-graph-policy.json",
        "commit": BASE,
        "sha256": POLICY_SHA,
    }


def quality_run():
    return {
        "repository": "github.com/hexalith/hexalith.frontcomposer",
        "workflow_path": ".github/workflows/quality.yml",
        "run_id": 7,
        "run_attempt": 1,
        "event": "push",
        "branch": "main",
        "head_sha": CANDIDATE,
        "conclusion": "success",
    }


def provenance(*, same_repository=False):
    document = {
        "ci": {
            "run": {
                "repository": "github.com/hexalith/hexalith.frontcomposer",
                "workflow_path": ".github/workflows/ci.yml",
                "run_id": 9,
                "run_attempt": 1,
                "event": "push",
                "branch": "main",
                "head_sha": CANDIDATE,
            },
            "evidence_sha256": "1" * 64,
        },
        "release": {
            "caller": {
                "repository": "github.com/hexalith/hexalith.frontcomposer",
                "workflow_path": ".github/workflows/release.yml",
                "commit": CANDIDATE,
                "blob_sha256": BLOB,
            },
            "reusable": {
                "repository": "github.com/hexalith/hexalith.builds",
                "workflow_path": ".github/workflows/domain-release.yml",
                "commit": BUILDS,
                "blob_sha256": POLICY_SHA,
            },
            "builds_execution_sha": BUILDS,
        },
    }
    if same_repository:
        document["release"]["reusable"].update(
            repository="github.com/hexalith/hexalith.frontcomposer",
            workflow_path=".github/workflows/release-publish.yml",
            commit=CANDIDATE,
        )
    document["definition_digest"] = canonical.canonical_digest({"ci": document["ci"], "release": document["release"]})
    return document


def attestation_expectations():
    return {
        "packages": [("Demo.1.2.3.nupkg", "4" * 64)],
        "repository_slug": "Hexalith/Hexalith.FrontComposer",
        "caller_workflow": ".github/workflows/release.yml",
        "repository_id": 1,
        "owner_id": 2,
        "candidate": CANDIDATE,
        "builds_sha": BUILDS,
        "run_id": 40,
        "run_attempt": 1,
    }


def attestation_statement(builder_id=attestation.RUNNER_BUILDER_ID, *, with_inputs=True):
    external = {
        "workflow": {
            "repository": "https://github.com/Hexalith/Hexalith.FrontComposer",
            "ref": "refs/heads/main",
            "path": ".github/workflows/release.yml",
        }
    }
    if with_inputs:
        external["inputs"] = {"attestation-fallback-request": ""}
    return {
        "_type": attestation.STATEMENT_TYPE,
        "subject": [{"name": "Demo.1.2.3.nupkg", "digest": {"sha256": "4" * 64}}],
        "predicateType": attestation.PREDICATE_TYPE,
        "predicate": {
            "buildDefinition": {
                "buildType": "https://actions.github.io/buildtypes/workflow/v1",
                "externalParameters": external,
                "internalParameters": {
                    "github": {
                        "event_name": "workflow_dispatch",
                        "repository_id": "1",
                        "repository_owner_id": "2",
                        "runner_environment": "github-hosted",
                    }
                },
                "resolvedDependencies": [
                    {
                        "uri": "git+https://github.com/Hexalith/Hexalith.FrontComposer@refs/heads/main",
                        "digest": {"gitCommit": CANDIDATE},
                    }
                ],
            },
            "runDetails": {
                "builder": {"id": builder_id},
                "metadata": {"invocationId": "https://github.com/Hexalith/Hexalith.FrontComposer/actions/runs/40/attempts/1"},
            },
        },
    }


def certificate_extensions(signer_sha):
    return {
        "1.3.6.1.4.1.57264.1.8": "https://token.actions.githubusercontent.com",
        "1.3.6.1.4.1.57264.1.10": signer_sha,
        "1.3.6.1.4.1.57264.1.11": "github-hosted",
        "1.3.6.1.4.1.57264.1.12": "https://github.com/Hexalith/Hexalith.FrontComposer",
        "1.3.6.1.4.1.57264.1.13": CANDIDATE,
        "1.3.6.1.4.1.57264.1.14": "refs/heads/main",
        "1.3.6.1.4.1.57264.1.15": "1",
        "1.3.6.1.4.1.57264.1.17": "2",
        "1.3.6.1.4.1.57264.1.18": f"{FRONTCOMPOSER_CALLER}@refs/heads/main",
        "1.3.6.1.4.1.57264.1.21": "https://github.com/Hexalith/Hexalith.FrontComposer/actions/runs/40/attempts/1",
    }


def zip_bytes(members, *, mode=None):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, payload in members:
            info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_DEFLATED
            if mode is not None:
                info.external_attr = mode << 16
            archive.writestr(info, payload)
    return buffer.getvalue()


class CanonicalTests(unittest.TestCase):
    def test_python_canonical_form_covers_the_required_escape_classes(self):
        value = {
            "quote": 'a"b',
            "slash": "a\\b",
            "controls": "\b\t\n\f\r",
            "del": "\u007f",
            "bmp": "é",
            "supplementary": "😀",
            "solidus": "a/b",
        }
        encoded = canonical.canonical_bytes(value)
        self.assertIn(b'\\"', encoded)
        self.assertIn(b"\\\\", encoded)
        self.assertIn(b"\\b\\t\\n\\f\\r", encoded)
        self.assertIn(b"\\u007f", encoded)
        self.assertIn(b"\\u00e9", encoded)
        self.assertIn(b"\\ud83d\\ude00", encoded)
        self.assertIn(b"a/b", encoded)
        self.assertFalse(encoded.endswith(b"\n"))

    def test_duplicate_members_non_integers_paths_and_dates_fail_closed(self):
        with self.assertRaises(canonical.ContractError):
            canonical.parse_json(b'{"a":1,"a":2}', "duplicate", max_bytes=100)
        with self.assertRaises(canonical.ContractError):
            canonical.expect_safe_integer(True, "flag")
        with self.assertRaises(canonical.ContractError):
            canonical.expect_version("01.0.0", "version")
        with self.assertRaises(canonical.ContractError):
            canonical.expect_version("1.0.0+build", "version")
        self.assertEqual("1.2.3-rc.1", canonical.expect_version("1.2.3-rc.1", "version"))
        with self.assertRaises(canonical.ContractError):
            canonical.expect_timestamp("2026-02-30T00:00:00Z", "invalid calendar date")
        with self.assertRaises(canonical.ContractError):
            canonical.expect_path("-leading-dash/file.txt", "dash")
        with self.assertRaises(canonical.ContractError):
            canonical.expect_path("dir/bad:name.txt", "colon")
        self.assertEqual(
            "2026-11-29T15:54:13Z",
            canonical.parse_http_date("Sun, 29 Nov 2026 15:54:13 GMT", "http date"),
        )
        with self.assertRaises(canonical.ContractError):
            canonical.parse_http_date("not-a-date", "http date")


class ArchiveTests(unittest.TestCase):
    def test_regular_members_round_trip_as_data(self):
        payload = zip_bytes([("packages/demo.1.2.3.nupkg", b"package-bytes"), ("publication-candidate.json", b"{}")])
        members = archive_scan.scan_archive(payload)
        self.assertEqual([b"package-bytes", b"{}"], [member.payload for member in members])

    def test_hostile_members_are_rejected_before_use(self):
        attacks = [
            zip_bytes([("../escape.txt", b"x")]),
            zip_bytes([("link.sh", b"#!/bin/sh\n")], mode=0o120777),
            zip_bytes([("notes/../../outside.txt", b"x")]),
            zip_bytes([(f"{'/'.join(f's{index}' for index in range(9))}/file.txt", b"x")]),
        ]
        for payload in attacks:
            with self.subTest(payload=payload[:80]):
                with self.assertRaises(canonical.ContractError):
                    archive_scan.scan_archive(payload)

    def test_compression_ratio_and_duplicate_names_fail_closed(self):
        with self.assertRaises(canonical.ContractError):
            archive_scan.scan_archive(zip_bytes([("bomb.txt", b"\0" * 2_000_000)]))
        duplicate = io.BytesIO()
        with zipfile.ZipFile(duplicate, "w") as archive:
            archive.writestr("same.txt", b"one")
            archive.writestr("same.txt", b"two")
        with self.assertRaises(canonical.ContractError):
            archive_scan.scan_archive(duplicate.getvalue())

    def test_materialized_script_is_not_executed(self):
        script = b"#!/bin/sh\ntouch executed-by-candidate\n"
        payload = zip_bytes([("hostile.sh", script), ("publication-candidate.json", b"{}")])
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "archive"
            previous = os.getcwd()
            os.chdir(temporary)
            try:
                members = archive_scan.materialize_archive(payload, destination)
                self.assertFalse((Path(temporary) / "executed-by-candidate").exists())
                self.assertEqual(script, next(member.payload for member in members if member.name == "hostile.sh"))
                self.assertTrue((destination / "hostile.sh").is_file())
                self.assertFalse((destination / "hostile.sh").stat().st_mode & stat.S_IXUSR)
            finally:
                os.chdir(previous)

    def test_archive_requires_no_execution_marker(self):
        release_evaluator = evaluator()
        release_evaluator["caller"]["commit"] = CANDIDATE
        release_evaluator["reusable"].update(
            repository="github.com/hexalith/hexalith.frontcomposer",
            workflow_path=".github/workflows/release-publish.yml",
            commit=CANDIDATE,
        )
        release_evaluator["definition_digest"] = canonical.canonical_digest({
            key: release_evaluator[key] for key in ("caller", "reusable", "actions")
        })
        document = {
            "schema": descriptor.DESCRIPTOR_SCHEMA,
            "release_run": {
                "repository": "github.com/hexalith/hexalith.frontcomposer",
                "workflow_path": ".github/workflows/release.yml",
                "run_id": 10,
                "run_attempt": 1,
            },
            "ci_run": ci_run_coordinate(),
            "quality_run": quality_run(),
            "candidate": CANDIDATE,
            "ci_handoff_sha256": BLOB,
            "dependency_policy": policy_projection(),
            "evaluator": release_evaluator,
            "release_plan": None,
            "evidence_files": None,
            "files": [],
        }
        payload = zip_bytes([("publication-candidate.json", canonical.canonical_bytes(document))])
        with mock.patch.dict(os.environ, clear=True):
            self.assertIn("publication-candidate.json", split_publication.authenticate_directory(payload))
        with tempfile.TemporaryDirectory() as temporary:
            marker = Path(temporary) / "marker"
            marker.touch()
            with mock.patch.dict(os.environ, {"SPLIT_EXECUTION_MARKER": str(marker)}):
                with self.assertRaisesRegex(canonical.ContractError, "before archive authentication"):
                    split_publication.authenticate_directory(payload)
        wrong_source = canonical_json(document)
        wrong_evaluator = wrong_source["evaluator"]
        wrong_evaluator["reusable"]["commit"] = OTHER
        wrong_evaluator["definition_digest"] = canonical.canonical_digest({
            key: wrong_evaluator[key] for key in ("caller", "reusable", "actions")
        })
        with self.assertRaisesRegex(canonical.ContractError, "publisher to the candidate"):
            descriptor.validate_descriptor(wrong_source)

    def test_inner_package_scan_rejects_preexisting_signature_dtd_and_policy_mismatch(self):
        pkg_bytes = make_nupkg("Demo", "1.2.3")
        sym_bytes = make_nupkg("Demo", "1.2.3")
        members = {
            "packages/Demo.1.2.3.nupkg": pkg_bytes,
            "packages/Demo.1.2.3.snupkg": sym_bytes,
            "evidence/sbom.spdx.json": b"{}",
            "evidence/benchmark-summary.json": b"{}",
            "evidence/checksums.sha256": b"x\n",
            "evidence/package-inventory.json": b"{}",
            "evidence/test-results.json": b"{}",
            "evidence/consumer-validation.json": b"{}",
            "release-notes.md": b"Notes\n",
        }
        doc = {
            "schema": descriptor.DESCRIPTOR_SCHEMA,
            "release_run": {
                "repository": "github.com/hexalith/hexalith.frontcomposer",
                "workflow_path": ".github/workflows/release.yml",
                "run_id": 10,
                "run_attempt": 1,
            },
            "ci_run": ci_run_coordinate(),
            "quality_run": quality_run(),
            "candidate": CANDIDATE,
            "ci_handoff_sha256": BLOB,
            "dependency_policy": policy_projection(),
            "evaluator": evaluator(),
            "release_plan": {
                "version": "1.2.3",
                "tag": "v1.2.3",
                "release_name": "Release 1.2.3",
                "release_notes_path": "release-notes.md",
            },
            "evidence_files": {
                "sbom": "evidence/sbom.spdx.json",
                "benchmark_summary": "evidence/benchmark-summary.json",
                "checksums": "evidence/checksums.sha256",
                "package_inventory": "evidence/package-inventory.json",
                "test_results": "evidence/test-results.json",
                "consumer_validation": "evidence/consumer-validation.json",
            },
            "files": [
                {
                    "path": path,
                    "asset_name": None if path == "release-notes.md" else Path(path).name,
                    "sha256": canonical.sha256_bytes(data),
                    "size": len(data),
                    "role": (
                        "package" if path.endswith(".nupkg")
                        else ("symbol" if path.endswith(".snupkg") else ("evidence" if path.startswith("evidence/") else "release-metadata"))
                    ),
                }
                for path, data in sorted(members.items())
            ],
        }
        validated = descriptor.validate_descriptor(doc, members)
        resolved = descriptor.validate_inner_packages(validated, members, release_package_ids=["Demo"])
        self.assertEqual(1, len(resolved))
        self.assertEqual("Demo", resolved[0]["package_id"])

        # Pre-existing .signature.p7s fails closed
        with self.assertRaisesRegex(canonical.ContractError, "pre-existing .signature.p7s"):
            descriptor.validate_inner_packages(
                validated,
                {**members, "packages/Demo.1.2.3.nupkg": make_nupkg("Demo", "1.2.3", include_signature=True)},
                release_package_ids=["Demo"],
            )
        # XML DTD fails closed
        with self.assertRaisesRegex(canonical.ContractError, "DTD or entity"):
            descriptor.validate_inner_packages(
                validated,
                {**members, "packages/Demo.1.2.3.nupkg": make_nupkg("Demo", "1.2.3", dtd=True)},
                release_package_ids=["Demo"],
            )
        # Policy package bijection mismatch fails closed
        with self.assertRaisesRegex(canonical.ContractError, "release_package_ids"):
            descriptor.validate_inner_packages(validated, members, release_package_ids=["Demo", "Other"])


class CiHandoffTests(unittest.TestCase):
    def test_handoff_requires_the_authenticated_ci_evaluator(self):
        ci_evaluator = evaluator()
        ci_evaluator["caller"].update(workflow_path=".github/workflows/ci.yml", commit=CANDIDATE)
        ci_evaluator["reusable"]["workflow_path"] = ".github/workflows/domain-ci.yml"
        run = {
            "repository": "github.com/hexalith/hexalith.frontcomposer",
            "workflow_path": ".github/workflows/ci.yml",
            "run_id": 9,
            "run_attempt": 1,
            "event": "push",
            "branch": "main",
            "candidate": CANDIDATE,
        }
        document = {
            "schema": handoff.CI_HANDOFF_SCHEMA,
            "run": run,
            "revisions": {"base": BASE, "candidate": CANDIDATE, "merge_base": None},
            "evaluator": ci_evaluator,
            "dependency_policy": policy_projection(),
            "dependency_graph": empty_graph(),
        }
        cases = [
            (".github/workflows/domain-ci.yml", CANDIDATE, None),
            (".github/workflows/domain-release.yml", CANDIDATE, "select the Builds CI workflow"),
            (".github/workflows/domain-ci.yml", OTHER, "caller commit does not match"),
        ]
        for workflow, revision, error in cases:
            with self.subTest(workflow=workflow, revision=revision):
                ci_evaluator["caller"]["commit"] = revision
                ci_evaluator["reusable"]["workflow_path"] = workflow
                ci_evaluator["definition_digest"] = canonical.canonical_digest({
                    key: ci_evaluator[key] for key in ("caller", "reusable", "actions")
                })
                raw = canonical.canonical_bytes(document)
                if error:
                    with self.assertRaisesRegex(canonical.ContractError, error):
                        handoff.validate_ci_handoff(document, raw)
                else:
                    verified = handoff.validate_ci_handoff(document, raw)
                    self.assertEqual(ci_evaluator, verified["evaluator"])
                    self.assertEqual(canonical.sha256_bytes(raw), verified["evidence_sha256"])

    def test_wire_evaluator_requires_four_member_caller_and_matches_spine_golden_vectors(self):
        ci_wire = {
            "caller": {
                "repository": "github.com/hexalith/hexalith.frontcomposer",
                "workflow_path": ".github/workflows/ci.yml",
                "commit": "1" * 40,
                "blob_sha256": "a" * 64,
            },
            "reusable": {
                "repository": "github.com/hexalith/hexalith.builds",
                "workflow_path": ".github/workflows/domain-ci.yml",
                "commit": "2" * 40,
                "blob_sha256": "b" * 64,
            },
            "actions": [
                {
                    "repository": "github.com/actions/checkout",
                    "path": "action.yml",
                    "commit": "3" * 40,
                    "blob_sha256": "c" * 64,
                }
            ],
            "definition_digest": "f4a568e1aca329bd82a8dae447ec8c46d994df07014f9a4cb65b532579f50815",
        }
        self.assertEqual(ci_wire, descriptor.validate_evaluator(ci_wire, "CI wire", candidate="1" * 40, ci=True))

        release_wire = {
            "caller": {
                "repository": "github.com/hexalith/hexalith.frontcomposer",
                "workflow_path": ".github/workflows/release.yml",
                "commit": "1" * 40,
                "blob_sha256": "e" * 64,
            },
            "reusable": {
                "repository": "github.com/hexalith/hexalith.frontcomposer",
                "workflow_path": ".github/workflows/release-publish.yml",
                "commit": "1" * 40,
                "blob_sha256": "d" * 64,
            },
            "actions": [
                {
                    "repository": "github.com/hexalith/hexalith.builds",
                    "path": "Github/publish-domain-release/action.yml",
                    "commit": "5" * 40,
                    "blob_sha256": "f" * 64,
                }
            ],
            "definition_digest": "24dce1edb7edfe7b46b9514cff6fb8da92765a5d49f2b369c0cc8d3876006d54",
        }
        self.assertEqual(release_wire, descriptor.validate_evaluator(release_wire, "Release wire", candidate="1" * 40))

        three_member = evaluator()
        del three_member["caller"]["commit"]
        three_member["definition_digest"] = canonical.canonical_digest({
            key: three_member[key] for key in ("caller", "reusable", "actions")
        })
        with self.assertRaisesRegex(canonical.ContractError, "caller"):
            descriptor.validate_evaluator(three_member, "Release three-member", candidate=CANDIDATE)

    def test_verification_handoff_publisher_artifacts_and_deferred_sentinel(self):
        base_payload = {
            "release_run": {
                "repository": "github.com/hexalith/hexalith.frontcomposer",
                "workflow_path": ".github/workflows/release.yml",
                "run_id": 40,
                "run_attempt": 1,
            },
            "job_results": {
                "verify-source": "success",
                "verify-release-policy": "success",
                "build-publication-candidate": "success",
                "release": "skipped",
            },
            "quality_run": quality_run(),
            "ci_handoff": {
                "repository": "github.com/hexalith/hexalith.frontcomposer",
                "workflow_path": ".github/workflows/ci.yml",
                "run_id": 9,
                "run_attempt": 1,
                "evidence_sha256": "1" * 64,
            },
            "candidate": CANDIDATE,
            "dependency_policy": policy_projection(),
            "publication_candidate": None,
            "publication_started_artifact": {
                "artifact_name": "publication-started-40-1",
                "artifact_id": 101,
                "archive_sha256": "2" * 64,
            },
            "publisher_evidence": None,
            "release": {
                "mode": "split-publication-v1",
                "version": None,
                "tag": None,
                "github_release_id": None,
                "publication_started": False,
                "published": False,
                "publish_gate_variable": None,
            },
            "prepublication_denial": None,
            "manifest": None,
            "attestation": None,
            "assets": [],
            "evaluator": evaluator(),
        }
        for valid_gate in (None, "false", "true"):
            with self.subTest(valid_gate=valid_gate):
                payload = canonical_json(base_payload)
                payload["release"]["publish_gate_variable"] = valid_gate
                built = handoff.build_verification_handoff(payload)
                self.assertEqual(valid_gate, built["release"]["publish_gate_variable"])
                self.assertEqual("publication-started-40-1", built["publication_started_artifact"]["artifact_name"])
                self.assertIsNone(built["publisher_evidence"])
        for invalid_gate in ("", True, False, 0):
            with self.subTest(invalid_gate=invalid_gate):
                payload = canonical_json(base_payload)
                payload["release"]["publish_gate_variable"] = invalid_gate
                with self.assertRaisesRegex(canonical.ContractError, "publish gate variable"):
                    handoff.build_verification_handoff(payload)

        # Closed publication-started.v1, publisher-result.v1, and deferred sentinel v1
        started = handoff.build_publication_started(
            {
                "schema": handoff.PUBLICATION_STARTED_SCHEMA,
                "release_run": base_payload["release_run"],
                "candidate": CANDIDATE,
                "version": "1.2.3",
                "tag": "v1.2.3",
                "started_at": "2026-11-29T12:00:00Z",
            }
        )
        self.assertEqual("v1.2.3", started["tag"])

        pub_res = handoff.build_publisher_result(
            {
                "schema": handoff.PUBLISHER_RESULT_SCHEMA,
                "release_run": base_payload["release_run"],
                "candidate": CANDIDATE,
                "prepublication_denial": "classification-blocked",
                "publication_started": False,
                "published": False,
                "github_release_id": None,
                "manifest": None,
                "attestation": None,
                "assets": [],
            }
        )
        self.assertEqual("classification-blocked", pub_res["prepublication_denial"])

        deferred = handoff.build_deferred_handoff(
            {
                "release_run": base_payload["release_run"],
                "job_results": {
                    "verify-source": "failure",
                    "verify-release-policy": "skipped",
                    "build-publication-candidate": "skipped",
                    "release": "skipped",
                },
                "candidate": CANDIDATE,
                "publish_gate_variable": "false",
                "error": "no successful push ci.yml handoff found",
            }
        )
        self.assertEqual(handoff.DEFERRED_HANDOFF_SCHEMA, deferred["schema"])
        self.assertEqual("failure", deferred["release_run"]["conclusion"])


class ManifestAndFallbackTests(unittest.TestCase):
    def test_manifest_v4_seals_all_seventeen_closed_members(self):
        for same_repository in (False, True):
            with self.subTest(same_repository=same_repository):
                workflow_provenance = provenance(same_repository=same_repository)
                sealed = manifest.seal_manifest(
                    commit_sha=CANDIDATE,
                    tag="v1.2.3",
                    run_id=40,
                    workflow_ref=manifest.FRONTCOMPOSER_WORKFLOW_REF,
                    sbom_hash="3" * 64,
                    benchmark_summary_hash="4" * 64,
                    packages=manifest_packages(attestation_status="attested", symbol=not same_repository),
                    release_definition_fingerprints=release_definition_fingerprints(),
                    package_set_fingerprint="5" * 64,
                    helper_version={"version": attestation.HELPER_VERSION, "content_sha256": "8" * 64},
                    dependency_graph=empty_graph(),
                    dependency_policy=policy_projection(),
                    quality_run=quality_run(),
                    attestation={
                        "status": "attested",
                        "bundle": {"path": "provenance-attestation.json", "sha256": "2" * 64},
                        "fallback": None,
                    },
                    workflow_provenance=workflow_provenance,
                    sealed_at="2026-10-30T18:00:00Z",
                )
                self.assertEqual(17, len(sealed))
                self.assertEqual(manifest.MANIFEST_SCHEMA, sealed["manifest_schema"])
                self.assertEqual(workflow_provenance, sealed["workflow_provenance"])
                self.assertEqual(sealed, manifest.verify_manifest(sealed, CANDIDATE))
                tampered = json.loads(canonical.canonical_bytes(sealed))
                tampered["quality_run"]["run_id"] = 8
                with self.assertRaises(canonical.ContractError):
                    manifest.verify_manifest(tampered, CANDIDATE)

                # Retired v3 "not-required" symbol sentinel must fail closed
                bad_sym = json.loads(canonical.canonical_bytes(sealed))
                bad_sym["packages"][0]["symbol_checksum"] = "not-required"
                with self.assertRaises(canonical.ContractError):
                    manifest.verify_manifest(bad_sym, CANDIDATE)

                if same_repository:
                    tampered = json.loads(canonical.canonical_bytes(sealed))
                    tampered_provenance = tampered["workflow_provenance"]
                    tampered_provenance["release"]["builds_execution_sha"] = OTHER
                    with self.assertRaisesRegex(canonical.ContractError, "definition_digest"):
                        manifest.verify_manifest(tampered, CANDIDATE)
                    tampered_provenance["definition_digest"] = canonical.canonical_digest(
                        {"ci": tampered_provenance["ci"], "release": tampered_provenance["release"]}
                    )
                    with self.assertRaisesRegex(canonical.ContractError, "manifest seal"):
                        manifest.verify_manifest(tampered, CANDIDATE)

    def test_same_repository_provenance_rejects_mismatched_coordinates(self):
        mismatches = [
            ("ci", "run", "repository", "github.com/hexalith/hexalith.tenants"),
            ("ci", "run", "head_sha", OTHER),
            ("release", "caller", "repository", "github.com/hexalith/hexalith.tenants"),
            ("release", "caller", "workflow_path", ".github/workflows/another-release.yml"),
            ("release", "caller", "commit", OTHER),
            ("release", "reusable", "repository", "github.com/hexalith/hexalith.tenants"),
            ("release", "reusable", "workflow_path", ".github/workflows/another-publisher.yml"),
            ("release", "reusable", "commit", BUILDS),
        ]
        for section, coordinate, field, replacement in mismatches:
            with self.subTest(coordinate=coordinate, field=field):
                document = provenance(same_repository=True)
                document[section][coordinate][field] = replacement
                document["definition_digest"] = canonical.canonical_digest({"ci": document["ci"], "release": document["release"]})
                with self.assertRaises(canonical.ContractError):
                    manifest.validate_workflow_provenance(document, CANDIDATE)

    def test_same_repository_provenance_still_requires_an_exact_builds_execution_sha(self):
        document = provenance(same_repository=True)
        document["release"]["builds_execution_sha"] = "refs/heads/main"
        document["definition_digest"] = canonical.canonical_digest({"ci": document["ci"], "release": document["release"]})
        with self.assertRaisesRegex(canonical.ContractError, "builds execution sha"):
            manifest.validate_workflow_provenance(document, CANDIDATE)

    def test_legacy_provenance_requires_the_exact_builds_execution_sha_as_the_reusable_commit(self):
        document = provenance()
        document["release"]["reusable"]["commit"] = CANDIDATE
        document["definition_digest"] = canonical.canonical_digest({"ci": document["ci"], "release": document["release"]})
        with self.assertRaisesRegex(canonical.ContractError, "selected Builds execution SHA"):
            manifest.validate_workflow_provenance(document, CANDIDATE)

    def test_fallback_digest_http_date_sampled_env_and_multi_owner_rules(self):
        digest = attestation.fallback_digest(
            fallback_definition_fingerprints(),
            "7" * 64,
            empty_graph()["graph_digest"],
            POLICY_SHA,
            provenance(same_repository=True)["definition_digest"],
        )
        self.assertEqual(64, len(digest))
        request = {
            "schema": attestation.FALLBACK_REQUEST_SCHEMA,
            "candidate": CANDIDATE,
            "ci_run": ci_run_coordinate(),
            "reason": "github-attestations-unavailable",
            "requested_by": "Release-Owner",
            "created_at": "2026-10-30T18:00:00Z",
            "expires_at": "2026-10-30T20:00:00Z",
            "fingerprints_sha256": digest,
            "authority": {"policy_commit": BASE, "policy_sha256": POLICY_SHA},
        }
        expected = {
            "candidate": CANDIDATE,
            "ci_run": request["ci_run"],
            "actor": "release-owner",
            "authority": request["authority"],
            "fingerprints_sha256": request["fingerprints_sha256"],
        }
        validated = attestation.validate_fallback_request(request, expected)
        request_sha = canonical.sha256_bytes(canonical.canonical_bytes(validated))
        # GitHub /approvals rows carry no can_admins_bypass field (H-1)
        approval = {
            "state": "approved",
            "comment": f"hexalith-attestation-fallback-v1:{request_sha}:40:1",
            "environments": [{"id": 5, "name": "production"}],
            "user": {"login": "Release-Owner", "id": 11},
        }
        env_resp, branch_policies = compliant_production_env()
        common = {
            "attestation_capability": "unsupported",
            "repository": "github.com/hexalith/hexalith.frontcomposer",
            "caller_workflow": ".github/workflows/release.yml",
            "environment_response": env_resp,
            "branch_policies": branch_policies,
            "release_owner_logins": ["release-owner"],
            "http_date": "Fri, 30 Oct 2026 19:00:00 GMT",
        }
        # Byte-identical duplicate rows collapse cleanly
        authorized = attestation.authorize_fallback(validated, [approval, approval], {**common, "run_id": 40, "run_attempt": 1})
        self.assertEqual(attestation.FALLBACK_AUTHORIZATION_SCHEMA, authorized["schema"])
        self.assertEqual("2026-10-30T19:00:00Z", authorized["approval"]["observed_at"])
        # Future-dated request (observed_at < created_at) fails closed
        with self.assertRaisesRegex(canonical.ContractError, "precedes request created_at"):
            attestation.authorize_fallback(
                validated, [approval], {**common, "run_id": 40, "run_attempt": 1, "http_date": "Fri, 30 Oct 2026 17:59:59 GMT"}
            )
        # Attempt 2 fails closed
        with self.assertRaisesRegex(canonical.ContractError, "run_attempt == 1"):
            attestation.authorize_fallback(validated, [approval], {**common, "run_id": 40, "run_attempt": 2})
        # Supported capability fails closed
        with self.assertRaises(canonical.ContractError):
            attestation.authorize_fallback(
                validated, [approval], {**common, "run_id": 40, "run_attempt": 1, "attestation_capability": "supported"}
            )
        # Multi-owner self-approval fails closed; distinct owner succeeds
        env_multi, _ = compliant_production_env(prevent_self_review=True)
        with self.assertRaisesRegex(canonical.ContractError, "distinct from requester"):
            attestation.authorize_fallback(
                validated,
                [approval],
                {
                    **common,
                    "environment_response": env_multi,
                    "release_owner_logins": ["other-owner", "release-owner"],
                    "dispatching_actor": "release-owner",
                    "triggering_actor": "release-owner",
                    "run_id": 40,
                    "run_attempt": 1,
                },
            )
        other_approval = {**approval, "user": {"login": "other-owner", "id": 12}}
        ok_multi = attestation.authorize_fallback(
            validated,
            [other_approval],
            {
                **common,
                "environment_response": env_multi,
                "release_owner_logins": ["other-owner", "release-owner"],
                "dispatching_actor": "release-owner",
                "triggering_actor": "release-owner",
                "run_id": 40,
                "run_attempt": 1,
            },
        )
        self.assertEqual("other-owner", ok_multi["approval"]["approvers"][0]["login"])


class AttestationTests(unittest.TestCase):
    def test_subject_checksums_uses_two_spaces(self):
        out = attestation.subject_checksums([("Demo.1.2.3.nupkg", "4" * 64)])
        self.assertEqual(f"{'4' * 64}  Demo.1.2.3.nupkg\n".encode("ascii"), out)

    def test_legacy_signer_matches_the_exact_builds_revision(self):
        expected = attestation_expectations()
        statement = attestation_statement(f"{BUILDS_SIGNER}@{BUILDS}")
        extensions = certificate_extensions(BUILDS)
        attestation.validate_statement(statement, expected)
        attestation.certificate_identity(extensions, expected)
        attestation.validate_statement(statement, expected, workflow_provenance=provenance())
        for ref in (CANDIDATE, "refs/heads/main"):
            with self.subTest(ref=ref):
                with self.assertRaisesRegex(canonical.ContractError, "builder id"):
                    attestation.validate_statement(attestation_statement(f"{BUILDS_SIGNER}@{ref}"), expected)
        with self.assertRaisesRegex(canonical.ContractError, r"\.1\.10"):
            attestation.certificate_identity(certificate_extensions(CANDIDATE), expected)

    def test_provenance_selects_the_frontcomposer_signer_with_runner_builder_and_oid18(self):
        expected = attestation_expectations()
        signer_id = f"{FRONTCOMPOSER_SIGNER}@{CANDIDATE}"
        extensions = {**certificate_extensions(CANDIDATE), "1.3.6.1.4.1.57264.1.9": signer_id}
        workflow_provenance = manifest.validate_workflow_provenance(provenance(same_repository=True), CANDIDATE)
        statement = attestation_statement(attestation.RUNNER_BUILDER_ID)
        attestation.validate_statement(
            statement, expected, workflow_provenance=workflow_provenance, verified_certificate_extensions=extensions
        )
        with self.assertRaisesRegex(canonical.ContractError, "cryptographically verified signer certificate"):
            attestation.validate_statement(statement, expected, workflow_provenance=workflow_provenance)
        attestation.certificate_identity(extensions, expected, workflow_provenance=workflow_provenance)
        with self.assertRaisesRegex(canonical.ContractError, "authenticated release"):
            attestation.validate_statement(
                statement,
                {**expected, "builds_sha": OTHER},
                workflow_provenance=workflow_provenance,
                verified_certificate_extensions=extensions,
            )
        # Missing/wrong OID .1.18 (BuildConfigURI) fails closed
        with self.assertRaisesRegex(canonical.ContractError, "build config URI"):
            attestation.validate_statement(
                statement,
                expected,
                workflow_provenance=workflow_provenance,
                verified_certificate_extensions={
                    **extensions,
                    "1.3.6.1.4.1.57264.1.18": f"{FRONTCOMPOSER_SIGNER}@refs/heads/main",
                },
            )
        # Non-runner builder id fails closed for same-repo live actions/attest
        with self.assertRaisesRegex(canonical.ContractError, "GitHub-hosted runner URI"):
            attestation.validate_statement(
                attestation_statement(signer_id),
                expected,
                workflow_provenance=workflow_provenance,
                verified_certificate_extensions=extensions,
            )

    def test_same_repository_builder_rejects_a_different_source_commit(self):
        statement = attestation_statement(attestation.RUNNER_BUILDER_ID)
        statement["predicate"]["buildDefinition"]["resolvedDependencies"][0]["digest"]["gitCommit"] = OTHER
        with self.assertRaisesRegex(canonical.ContractError, "resolved dependency"):
            attestation.validate_statement(
                statement, attestation_expectations(), workflow_provenance=provenance(same_repository=True)
            )

    def test_statement_rejects_an_extra_subject(self):
        statement = attestation_statement(f"{BUILDS_SIGNER}@{BUILDS}")
        statement["subject"].append({"name": "extra.nupkg", "digest": {"sha256": "5" * 64}})
        with self.assertRaisesRegex(canonical.ContractError, "authenticated package set"):
            attestation.validate_statement(statement, attestation_expectations())


class PublicationBoundaryTests(unittest.TestCase):
    def test_builder_authorization_claim_cannot_publish(self):
        result = publication.classify(
            {
                "publish_gate": "true",
                "release_plan": {"version": "1.2.3"},
                "attestation_verified": True,
                "manifest_verified": True,
                "live_verified": True,
                "bindings_verified": True,
                "archive_verified": True,
                "builder_authorizes": True,
            }
        )
        self.assertFalse(result["publish_authorized"])
        self.assertEqual("classification-blocked", result["prepublication_denial"])

    def test_non_true_gate_never_authorizes(self):
        for value in (None, "", "TRUE", " true", "false"):
            result = publication.classify({"publish_gate": value, "release_plan": {"version": "1.2.3"}})
            self.assertFalse(result["publish_authorized"])

    def test_prepublication_controls_and_anti_squatting(self):
        env_resp, branch_policies = compliant_production_env()
        approvals = [
            {
                "state": "approved",
                "environments": [{"id": 5, "name": "production"}],
                "user": {"login": "Release-Owner", "id": 11},
            }
        ]
        verdict = publication.verify_prepublication_controls(
            run_attempt=1,
            environment_response=env_resp,
            branch_policies=branch_policies,
            approvals=approvals,
            release_owner_logins=["release-owner"],
            dispatching_actor="release-owner",
            triggering_actor="release-owner",
            policy_nuget_user="hexalith",
            workflow_nuget_user="hexalith",
            run_artifacts=[{"name": "publication-candidate-40-1"}],
            run_id=40,
        )
        self.assertTrue(verdict["ok"])

        # Pre-squatted target artifact fails closed
        with self.assertRaisesRegex(canonical.ContractError, "pre-squatted"):
            publication.verify_prepublication_controls(
                run_attempt=1,
                environment_response=env_resp,
                branch_policies=branch_policies,
                approvals=approvals,
                release_owner_logins=["release-owner"],
                dispatching_actor="release-owner",
                triggering_actor="release-owner",
                policy_nuget_user="hexalith",
                workflow_nuget_user="hexalith",
                run_artifacts=[{"name": "publication-candidate-40-1"}, {"name": "publication-started-40-1"}],
                run_id=40,
            )

        # Tag branch policy fails closed
        with self.assertRaisesRegex(canonical.ContractError, "exact single deployment policy"):
            publication.verify_prepublication_controls(
                run_attempt=1,
                environment_response=env_resp,
                branch_policies=[{"name": "main", "type": "branch"}, {"name": "v*", "type": "tag"}],
                approvals=approvals,
                release_owner_logins=["release-owner"],
                dispatching_actor="release-owner",
                triggering_actor="release-owner",
                policy_nuget_user="hexalith",
                workflow_nuget_user="hexalith",
                run_artifacts=[{"name": "publication-candidate-40-1"}],
                run_id=40,
            )

        # nuget_user mismatch fails closed
        with self.assertRaisesRegex(canonical.ContractError, "nuget_user"):
            publication.verify_prepublication_controls(
                run_attempt=1,
                environment_response=env_resp,
                branch_policies=branch_policies,
                approvals=approvals,
                release_owner_logins=["release-owner"],
                dispatching_actor="release-owner",
                triggering_actor="release-owner",
                policy_nuget_user="hexalith",
                workflow_nuget_user="attacker",
                run_artifacts=[{"name": "publication-candidate-40-1"}],
                run_id=40,
            )

    def test_verify_release_policy_blobs_and_select_exact_push_run(self):
        caller = {
            "repository": descriptor.FRONTCOMPOSER_REPOSITORY,
            "workflow_path": descriptor.FRONTCOMPOSER_RELEASE_WORKFLOW,
            "blob_sha256": BLOB,
        }
        reusable = {
            "repository": descriptor.FRONTCOMPOSER_REPOSITORY,
            "workflow_path": descriptor.FRONTCOMPOSER_PUBLISH_WORKFLOW,
            "commit": BASE,
            "blob_sha256": POLICY_SHA,
        }
        actions = [
            {
                "repository": descriptor.BUILDS_REPOSITORY,
                "path": "Github/split-publication/action.yml",
                "commit": BUILDS,
                "blob_sha256": "9" * 64,
            }
        ]
        row = {
            "stage": "release",
            "caller": caller,
            "reusable": reusable,
            "actions": actions,
            "closure_digest": canonical.canonical_digest(
                {"stage": "release", "caller": caller, "reusable": reusable, "actions": actions}
            ),
        }
        policy = {
            "release_implementation_action_paths": ["Github/split-publication/action.yml"],
            "evaluator_authorizations": {"release": [row]},
        }
        verdict = publication.verify_release_policy_blobs(
            policy=policy, caller_blob_sha256=BLOB, publisher_blob_sha256=POLICY_SHA
        )
        self.assertEqual(BUILDS, verdict["builds_execution_sha"])
        with self.assertRaisesRegex(canonical.ContractError, "exactly one active release policy row"):
            publication.verify_release_policy_blobs(
                policy=policy, caller_blob_sha256=BLOB, publisher_blob_sha256="0" * 64
            )

        selected = publication.select_exact_push_run(
            [
                {"id": 1, "event": "push", "head_branch": "main", "status": "completed", "conclusion": "failure", "head_sha": CANDIDATE},
                {"id": 2, "run_attempt": 1, "event": "push", "head_branch": "main", "status": "completed", "conclusion": "success", "head_sha": CANDIDATE},
            ],
            workflow_path=".github/workflows/ci.yml",
            candidate=CANDIDATE,
        )
        self.assertEqual(2, selected["run_id"])

    def test_marker_precedes_the_first_mutation_and_exact_bytes_are_required(self):
        package = zip_bytes([("lib/demo.dll", b"exact")])
        signed = zip_bytes([("lib/demo.dll", b"exact"), (".signature.p7s", b"repository-signature")])
        calls = []
        started = {"value": False}

        class FakeTransport(publication.Transport):
            def request(self, method, url, headers, body):
                calls.append((method, url, started["value"], "X-NuGet-ApiKey" in headers))
                if method in {"POST", "PUT", "PATCH"} and not started["value"]:
                    raise AssertionError("mutation preceded the publication marker")
                if url.endswith("/index.json"):
                    body = json.dumps(
                        {
                            "resources": [
                                {"@type": "PackagePublish/2.0.0", "@id": "https://www.nuget.org/api/v2/package"},
                                {"@type": "PackageBaseAddress/3.0.0", "@id": "https://api.nuget.org/v3-flatcontainer/"},
                            ]
                        }
                    ).encode()
                    return publication.Response(200, {}, body)
                if method == "GET" and started["value"] and url.endswith("/git/ref/tags/v1.2.3"):
                    return publication.Response(200, {}, json.dumps({"object": {"sha": CANDIDATE}}).encode())
                if method == "GET" and ("/git/ref/tags/" in url or "/releases/tags/" in url or "v3-flatcontainer" in url):
                    if started["value"] and url.endswith(".nupkg"):
                        return publication.Response(200, {}, signed)
                    return publication.Response(404, {}, b"")
                if method == "POST" and url.endswith("/releases"):
                    return publication.Response(201, {}, json.dumps({"id": 70, "upload_url": "https://uploads.github.com/repos/Hexalith/Hexalith.FrontComposer/releases/70/assets{?name,label}"}).encode())
                if method == "POST" and urlsplit(url).hostname == "uploads.github.com":
                    return publication.Response(201, {}, b"{}")
                if method == "PUT":
                    if headers.get("X-NuGet-ApiKey") != "secret-nuget-key":
                        raise AssertionError("NuGet publication did not receive the environment credential")
                    return publication.Response(201, {}, b"")
                if method == "PATCH":
                    return publication.Response(200, {}, b"{}")
                raise AssertionError((method, url))

        def mark():
            started["value"] = True

        result = publication.execute_publication(
            transport=FakeTransport(),
            token="github-token",
            nuget_api_key="secret-nuget-key",
            repository_slug="Hexalith/Hexalith.FrontComposer",
            candidate=CANDIDATE,
            plan={"version": "1.2.3", "tag": "v1.2.3", "release_name": "FrontComposer 1.2.3"},
            notes="Release 1.2.3\n",
            packages=[("Demo", "Demo.1.2.3.nupkg", package)],
            assets=[("Demo.1.2.3.nupkg", package)],
            mark_started=mark,
        )
        self.assertEqual(70, result["github_release_id"])
        self.assertTrue(started["value"])
        self.assertNotIn("secret-nuget-key", json.dumps(calls))

    def test_duplicate_destination_names_are_rejected_case_insensitively(self):
        with self.assertRaises(canonical.ContractError):
            handoff.durable_asset_names(4, 1, ["PUBLICATION-CANDIDATE.JSON"], "provenance-attestation.json")

    def test_artifact_redirect_allowlist_and_private_ip_rejection(self):
        for good in (
            "https://objects.githubusercontent.com/archive.zip",
            "https://release-assets.githubusercontent.com/file.zip",
            "https://acct.blob.core.windows.net/container/blob",
            "https://pipelinesghubeus1.actions.githubusercontent.com/artifact",
        ):
            location, headers = publication.redirected_artifact_request(good, resolve_host=lambda _h: ["185.199.108.133"])
            self.assertEqual({}, headers)
            self.assertEqual(good, location)
        for bad in (
            "https://user:pass@objects.githubusercontent.com/archive.zip",
            "http://objects.githubusercontent.com/archive.zip",
            "https://evil.example.com/archive.zip",
            "https://127.0.0.1/archive.zip",
        ):
            with self.assertRaises(canonical.ContractError):
                publication.redirected_artifact_request(bad)
        with self.assertRaisesRegex(canonical.ContractError, "non-public IP"):
            publication.redirected_artifact_request(
                "https://objects.githubusercontent.com/archive.zip",
                resolve_host=lambda _h: ["127.0.0.1"],
            )


class GraphTests(unittest.TestCase):
    def test_live_reconstruction_matches_the_sealed_graph_and_catalog_hash(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            builds = self.commit_repository(root / "builds", {"Props/Directory.Packages.props": b"catalog-v1\n"})
            child = self.commit_repository(root / "child", {"README.md": b"child\n"})
            modules = "\n".join(
                [
                    '[submodule "references/Hexalith.Builds"]',
                    "path = references/Hexalith.Builds",
                    "url = https://github.com/Hexalith/Hexalith.Builds.git",
                    '[submodule "references/Hexalith.Commons"]',
                    "path = references/Hexalith.Commons",
                    "url = git@github.com:Hexalith/Hexalith.Commons.git",
                ]
            ).encode()
            front = self.commit_repository(
                root / "front",
                {".gitmodules": modules, "README.md": b"front\n"},
                gitlinks={
                    "references/Hexalith.Builds": builds,
                    "references/Hexalith.Commons": child,
                },
            )
            reader = graph.GitDirectoryReader(
                {
                    "github.com/hexalith/hexalith.frontcomposer": root / "front",
                    "github.com/hexalith/hexalith.builds": root / "builds",
                    "github.com/hexalith/hexalith.commons": root / "child",
                }
            )
            trusted = set(reader.repositories)
            reconstructed = graph.reconstruct_graph(reader, "github.com/hexalith/hexalith.frontcomposer", front, trusted)
            self.assertEqual(reconstructed, graph.validate_graph(reconstructed))
            builds_edge = next(edge for edge in reconstructed["edges"] if edge["repository"].endswith("hexalith.builds"))
            self.assertEqual(canonical.sha256_bytes(b"catalog-v1\n"), builds_edge["catalog_sha256"])
            self.assertIsNone(builds_edge["catalog_contract_version"])
            tampered = json.loads(canonical.canonical_bytes(reconstructed))
            tampered["edges"][0]["commit"] = OTHER
            tampered["graph_digest"] = canonical.canonical_digest({key: tampered[key] for key in ("schema", "root", "edge_count", "edges")})
            self.assertNotEqual(reconstructed, graph.validate_graph(tampered))

    def test_live_reconstruction_honors_ad12a_consumer_projection_and_transition(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            builds = self.commit_repository(root / "builds", {"Props/Directory.Packages.props": b"catalog-v1\n"})
            inventory_commit = "7" * 40
            platform_modules_v1 = "\n".join(
                [
                    '[submodule "references/Hexalith.Builds"]',
                    "path = references/Hexalith.Builds",
                    "url = https://github.com/Hexalith/Hexalith.Builds.git",
                    '[submodule "references/Hexalith.Agents"]',
                    "path = references/Hexalith.Agents",
                    "url = https://github.com/Hexalith/Hexalith.Agents.git",
                ]
            ).encode()
            source_v1 = b"namespace Hexalith.Platform;\n"
            platform_v1 = self.commit_repository(
                root / "platform",
                {".gitmodules": platform_modules_v1, "DaprSelfHostedMtls.cs": source_v1},
                gitlinks={
                    "references/Hexalith.Builds": builds,
                    "references/Hexalith.Agents": inventory_commit,
                },
            )
            front_modules = "\n".join(
                [
                    '[submodule "references/Hexalith.Builds"]',
                    "path = references/Hexalith.Builds",
                    "url = https://github.com/Hexalith/Hexalith.Builds.git",
                    '[submodule "references/Hexalith.Platform"]',
                    "path = references/Hexalith.Platform",
                    "url = https://github.com/Hexalith/Hexalith.Platform.git",
                ]
            ).encode()
            front_v1 = self.commit_repository(
                root / "front",
                {".gitmodules": front_modules, "README.md": b"front\n"},
                gitlinks={
                    "references/Hexalith.Builds": builds,
                    "references/Hexalith.Platform": platform_v1,
                },
            )
            raw_platform_edges_v1 = [
                {
                    "owner_repository": "github.com/hexalith/hexalith.platform",
                    "owner_commit": platform_v1,
                    "path": "references/Hexalith.Agents",
                    "repository": "github.com/hexalith/hexalith.agents",
                    "commit": inventory_commit,
                    "depth": 2,
                },
                {
                    "owner_repository": "github.com/hexalith/hexalith.platform",
                    "owner_commit": platform_v1,
                    "path": "references/Hexalith.Builds",
                    "repository": "github.com/hexalith/hexalith.builds",
                    "commit": builds,
                    "depth": 2,
                },
            ]
            projection_v1 = {
                "owner_commit": platform_v1,
                "gitmodules_sha256": canonical.sha256_bytes(platform_modules_v1),
                "inventory_sha256": canonical.canonical_digest(raw_platform_edges_v1),
                "inventory_only_identities": ["github.com/hexalith/hexalith.agents"],
                "source_files": {"DaprSelfHostedMtls.cs": canonical.sha256_bytes(source_v1)},
                "root_selectors_sha256": "1" * 64,
                "consumer_configuration_sha256": "2" * 64,
            }
            policy = {
                "trusted_identities": [
                    {"identity": "github.com/hexalith/hexalith.frontcomposer"},
                    {"identity": "github.com/hexalith/hexalith.builds"},
                    {"identity": "github.com/hexalith/hexalith.platform"},
                ],
                "module_build_registry": {
                    "github.com/hexalith/hexalith.platform": {"disposition": "evidence-only"},
                },
                "consumer_source_projections": {
                    "github.com/hexalith/hexalith.platform": projection_v1,
                },
            }
            reader = graph.GitDirectoryReader(
                {
                    "github.com/hexalith/hexalith.frontcomposer": root / "front",
                    "github.com/hexalith/hexalith.builds": root / "builds",
                    "github.com/hexalith/hexalith.platform": root / "platform",
                }
            )
            trusted = {row["identity"] for row in policy["trusted_identities"]}
            with self.assertRaisesRegex(canonical.ContractError, "untrusted github.com/hexalith/hexalith.agents"):
                graph.reconstruct_graph(reader, "github.com/hexalith/hexalith.frontcomposer", front_v1, trusted)

            reconstructed = graph.reconstruct_graph(
                reader, "github.com/hexalith/hexalith.frontcomposer", front_v1, trusted, policy=policy
            )
            self.assertEqual(reconstructed, graph.verify_live(reader, reconstructed, trusted, policy=policy))

            # Same owner_commit transition differing only in consumer_configuration_sha256 succeeds
            config_transition_policy = {
                **canonical_json(policy),
                "consumer_projection_transition": {
                    "owner_repository": "github.com/hexalith/hexalith.platform",
                    "to": {**projection_v1, "consumer_configuration_sha256": "3" * 64},
                    "profiles": {},
                },
            }
            self.assertEqual(
                reconstructed,
                graph.verify_live(reader, reconstructed, trusted, policy=config_transition_policy),
            )

            # Distinct owner_commit transition also succeeds
            source_v2 = b"namespace Hexalith.Platform;\n// v2\n"
            (root / "platform" / "DaprSelfHostedMtls.cs").write_bytes(source_v2)
            subprocess.run(["git", "-C", str(root / "platform"), "add", "DaprSelfHostedMtls.cs"], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(root / "platform"), "-c", "user.email=test@example.com", "-c", "user.name=test", "commit", "-m", "v2"],
                check=True,
                capture_output=True,
            )
            platform_v2 = subprocess.run(
                ["git", "-C", str(root / "platform"), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
            ).stdout.strip()
            subprocess.run(
                ["git", "-C", str(root / "front"), "update-index", "--cacheinfo", f"160000,{platform_v2},references/Hexalith.Platform"],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "-C", str(root / "front"), "-c", "user.email=test@example.com", "-c", "user.name=test", "commit", "-m", "advance platform"],
                check=True,
                capture_output=True,
            )
            front_v2 = subprocess.run(
                ["git", "-C", str(root / "front"), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
            ).stdout.strip()
            raw_platform_edges_v2 = [{**edge, "owner_commit": platform_v2} for edge in raw_platform_edges_v1]
            transition_policy = {
                **canonical_json(policy),
                "consumer_projection_transition": {
                    "owner_repository": "github.com/hexalith/hexalith.platform",
                    "to": {
                        "owner_commit": platform_v2,
                        "gitmodules_sha256": canonical.sha256_bytes(platform_modules_v1),
                        "inventory_sha256": canonical.canonical_digest(raw_platform_edges_v2),
                        "inventory_only_identities": ["github.com/hexalith/hexalith.agents"],
                        "source_files": {"DaprSelfHostedMtls.cs": canonical.sha256_bytes(source_v2)},
                    },
                    "profiles": {},
                },
            }
            reconstructed_v2 = graph.reconstruct_graph(
                reader, "github.com/hexalith/hexalith.frontcomposer", front_v2, trusted, policy=transition_policy
            )
            self.assertEqual(reconstructed_v2, graph.verify_live(reader, reconstructed_v2, trusted, policy=transition_policy))

    def commit_repository(self, directory: Path, files: dict[str, bytes], gitlinks: dict[str, str] | None = None) -> str:
        directory.mkdir()
        subprocess.run(["git", "init", str(directory)], check=True, capture_output=True)
        for name, payload in files.items():
            path = directory / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
            subprocess.run(["git", "-C", str(directory), "add", name], check=True, capture_output=True)
        if gitlinks:
            for path, commit in gitlinks.items():
                subprocess.run(
                    ["git", "-C", str(directory), "update-index", "--add", "--cacheinfo", f"160000,{commit},{path}"],
                    check=True,
                    capture_output=True,
                )
        subprocess.run(
            ["git", "-C", str(directory), "-c", "user.email=test@example.com", "-c", "user.name=test", "commit", "-m", "fixture"],
            check=True,
            capture_output=True,
        )
        return subprocess.run(["git", "-C", str(directory), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()


class WorkspaceInputTests(unittest.TestCase):
    def test_relative_and_absolute_inputs_stay_inside_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            for value in ("nested/output.json", str(workspace / "nested/output.json")):
                with self.subTest(value=value), mock.patch.object(split_publication.Path, "cwd", return_value=workspace), \
                        mock.patch.dict(os.environ, {"SPLIT_OUTPUT": value}):
                    self.assertEqual(workspace / "nested/output.json", split_publication._workspace_path("SPLIT_OUTPUT"))

    def test_traversal_and_symlinks_cannot_select_external_files(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            workspace = base / "workspace"
            workspace.mkdir()
            protected = base / "protected.json"
            protected.write_text("private input", encoding="utf-8")
            link = workspace / "linked.json"
            link.symlink_to(protected)
            for value in ("../protected.json", str(protected), str(link)):
                with self.subTest(value=value), mock.patch.object(split_publication.Path, "cwd", return_value=workspace), \
                        mock.patch.dict(os.environ, {"SPLIT_METADATA": value}), \
                        mock.patch.object(split_publication, "parse_json") as parse, \
                        mock.patch.object(sys, "stderr", io.StringIO()):
                    self.assertEqual(1, split_publication.main(["prepare-candidate"]))
                    parse.assert_not_called()
                    self.assertEqual("private input", protected.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
