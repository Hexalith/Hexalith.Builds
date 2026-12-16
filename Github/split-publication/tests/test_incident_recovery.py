"""Offline replay of protected preservation, interrupted writes and independent read-back."""

from __future__ import annotations

import base64
import dataclasses
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock
from urllib.parse import quote, unquote

from test_post_release_verifier import (ACTIONS, CANDIDATE, CI, CREATED, FRONT, GITHUB, OTHER, QUALITY, RELEASE, ROOT,
                                        START, STORAGE, TOKEN, VERIFY, VERIFIER_BASE, VERIFIER_HEAD,
                                        Replay, data, digest, list_url, row, run_url, zip_bytes)
import descriptor
import handoff
import incident_clearance as clearance
import incident_recovery as recovery
import incident_recovery_action as action
import incident_recovery_store as store
import post_release as verifier
from post_release_reads import Coordinate, Reads
import protected_publisher as fixed
import publication


RECOVERY = Coordinate(81, 1, VERIFIER_HEAD)
PIN = "b7" * 20
WRITE_TOKEN = "fixture-exclusive-write-token"
BACK_TOKEN = "fixture-independent-read-only-token"
LIST = GITHUB + "/releases?per_page=100&page=1"
REFS = GITHUB + "/git/refs"
RUN_INDEX = "https://api.github.com" + store.RUN_INDEX + "?per_page=100&page=1"
REPO = "https://api.github.com" + recovery.ROOT
SECURITY_REF = "https://api.github.com" + clearance.REF_PATH
ISSUER = {"issuer": "fixture-security", "key_id": "ed25519-1"}
# RFC 8032 test vector, never an operational signing key.
FIXTURE_SEED = "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
FIXTURE_PUBLIC = base64.b64encode(bytes.fromhex(
    "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")).decode()
TRUST = {"schema": clearance.TRUST_SCHEMA, "keys": [{**ISSUER, "public_key": FIXTURE_PUBLIC}]}
LIVE = {"schema": clearance.REVOCATIONS_SCHEMA, "revoked_keys": []}


def timestamp(value):
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def sign(signed, seed=FIXTURE_SEED):
    signer = """
        const {createPrivateKey, sign} = require('node:crypto');
        const {readFileSync} = require('node:fs');
        const der = Buffer.from('302e020100300506032b657004220420' + process.argv[1], 'hex');
        const key = createPrivateKey({key: der, type: 'pkcs8', format: 'der'});
        process.stdout.write(sign(null, readFileSync(0), key).toString('base64'));
    """
    signature = subprocess.run(["node", "-e", signer, seed], input=data(signed), check=True,
                               capture_output=True, timeout=10).stdout.decode("ascii")
    return {"signed": signed, "signature": signature}


def tag(selected=RECOVERY, release=RELEASE):
    return recovery.key(recovery.Attempt.of(release), recovery.Attempt.of(selected))


def tag_url(selected=RECOVERY, release=RELEASE):
    return GITHUB + "/git/ref/tags/" + quote(tag(selected, release), safe="")


def incident_read_url(selected=RECOVERY, release=RELEASE):
    return GITHUB + "/releases/tags/" + quote(tag(selected, release), safe="")


def ref_prefix(release=RELEASE):
    return GITHUB + f"/git/matching-refs/tags/release-evidence/incident/{release.run_id}-{release.run_attempt}/"


class GitHub:
    def __init__(self):
        self.refs = {}
        self.releases = {}
        self.assets = {}
        self.bodies = {}
        self.calls = []
        self.back_reads = []
        self.failure = None
        self.mutable = False
        self.corrupt_draft_bytes = False
        self.create = 0

    @staticmethod
    def reply(value=None, status=200):
        return publication.Response(status, {}, value if isinstance(value, bytes) else data(value))

    def get(self, url, *, drafts):
        release_prefix = GITHUB + "/releases/"
        if url == LIST:
            return self.reply([r for r in self.releases.values() if drafts or not r["draft"]])
        if url.startswith(GITHUB + "/git/matching-refs/tags/"):
            prefix = "refs/tags/" + url.split("/git/matching-refs/tags/", 1)[1]
            return self.reply([r for key, r in self.refs.items() if key.startswith(prefix)])
        if "/git/ref/tags/release-evidence" in url:
            name = "refs/tags/" + unquote(url.split("/git/ref/tags/")[1])
            value = self.refs.get(name)
            return self.reply(value, 200 if value else 404)
        if url.startswith(release_prefix + "tags/release-evidence"):
            name = unquote(url.split("/tags/", 1)[1])
            values = [r for r in self.releases.values() if r["tag_name"] == name and not r["draft"]]
            return self.reply(values[0] if values else None, 200 if values else 404)
        if url.startswith(release_prefix + "assets/") and url.split("/")[-1].isdigit():
            asset_id = int(url.split("/")[-1])
            if asset_id in self.bodies:
                value = self.bodies[asset_id]
                return self.reply(b"x" * len(value) if drafts and self.corrupt_draft_bytes else value)
        if url.startswith(release_prefix):
            suffix = url.removeprefix(release_prefix)
            if suffix.split("/", 1)[0].isdigit():
                release_id = int(suffix.split("/", 1)[0])
                if release_id in self.releases:
                    release = self.releases[release_id]
                    if not drafts and release["draft"]:
                        return self.reply(status=404)
                    if suffix.endswith(f"/assets?per_page=100&page=1"):
                        return self.reply(self.assets[release_id])
                    if suffix == str(release_id):
                        return self.reply(release)
        return None

    def mutation_port(self, expected_tag):
        github = self
        ref = "refs/tags/" + expected_tag
        class StrictWrite:
            def request(self, method, url, headers, body):
                assert headers["authorization"] == "Bearer " + WRITE_TOKEN
                assert method in ("POST", "PATCH") and isinstance(body, bytes)
                github.calls.append((method, url, body))
                if github.failure and len(github.calls) == github.failure[0]:
                    status = github.failure[1]
                    if status == "crash":
                        raise OSError("simulated runner loss")
                    return github.reply(status=status)
                if url == REFS:
                    assert method == "POST" and json.loads(body) == {"ref": ref, "sha": CANDIDATE}
                    if ref in github.refs:
                        return github.reply(status=422)
                    value = {"ref": ref, "object": {"type": "commit", "sha": CANDIDATE}}
                    github.refs[ref] = value
                    return github.reply(value, 201)
                if url == GITHUB + "/releases":
                    assert method == "POST" and ref in github.refs
                    doc = json.loads(body)
                    assert doc == {"draft": True, "make_latest": "false", "name": expected_tag,
                                   "prerelease": True, "tag_name": expected_tag, "target_commitish": CANDIDATE}
                    github.create += 1
                    release_id = 5000 + github.create
                    value = {k: v for k, v in doc.items() if k != "make_latest"}
                    value.update(id=release_id, immutable=False)
                    github.releases[release_id], github.assets[release_id] = value, []
                    return github.reply(value, 201)
                matches = [ident for ident, meta in github.releases.items() if meta["tag_name"] == expected_tag]
                assert len(matches) == 1
                release_id = matches[0]
                target = github.releases[release_id]
                assert target["draft"] and not target["immutable"]
                upload = f"https://uploads.github.com{store.RELEASES}/{release_id}/assets?name="
                if url.startswith(upload):
                    assert method == "POST"
                    name = unquote(url[len(upload):])
                    assert all(name.lower() != r["name"].lower() for r in github.assets[release_id])
                    asset_id = 6000 + len(github.bodies)
                    meta = {"id": asset_id, "name": name, "size": len(body), "state": "uploaded",
                            "digest": "sha256:" + digest(body)}
                    github.assets[release_id].append(meta)
                    github.bodies[asset_id] = body
                    return github.reply(meta, 201)
                assert (method, url) == ("PATCH", GITHUB + f"/releases/{release_id}")
                assert json.loads(body) == {"draft": False, "make_latest": "false"}
                target.update(draft=False, immutable=not github.mutable)
                return github.reply(target)
        return StrictWrite()

    def back_port(self):
        github = self
        class SeparateRead:
            def get(self, url, headers, limit):
                assert headers["authorization"] == "Bearer " + BACK_TOKEN
                response = github.get(url, drafts=False)
                assert url.startswith(GITHUB + "/") and response is not None
                github.back_reads.append(url)
                return response
        return SeparateRead()


class IncidentReplay(Replay):
    def __init__(self):
        super().__init__()
        self.github = GitHub()
        self.now = datetime(2026, 12, 6, 12, 30, tzinfo=timezone.utc)
        self.before_read = lambda url: None
        self.security_version = 0
        self.selected = RECOVERY
        action_raw = (ROOT.parent / "preserve-release-incident/action.yml").read_bytes()
        caller = (f"jobs:\n  recover:\n    environment: production\n    steps:\n"
                  f"      - uses: Hexalith/Hexalith.Builds/Github/preserve-release-incident@{PIN}\n").encode()
        self.active = row("incident_recovery", {"repository": FRONT, "workflow_path": recovery.WORKFLOW,
                                              "blob_sha256": digest(caller)}, None,
                          [{"repository": descriptor.BUILDS_REPOSITORY, "path": action.ACTION_PATH,
                            "commit": PIN, "blob_sha256": digest(action_raw)}])
        self.stage_policy["evaluator_authorizations"]["incident_recovery"] = [self.active]
        self.stage_policy.update(release_owner_logins=["dispatcher", "release-owner"],
                                 release_owner_user_ids={"dispatcher": 32, "release-owner": 21})
        self.stage_policy[clearance.TRUST_MEMBER] = TRUST
        self.object(FRONT, self.selected.head_sha, recovery.WORKFLOW, caller)
        self.object(descriptor.BUILDS_REPOSITORY, PIN, action.ACTION_PATH, action_raw)
        self.compare(descriptor.BUILDS_REPOSITORY, action.LINEAGE, PIN)
        self.port.set(GITHUB + "/git/ref/heads/main", {"ref": "refs/heads/main", "object": {
            "type": "commit", "sha": self.selected.head_sha}})
        self.port.set(REPO, {"id": 101, "full_name": action.SLUG, "owner": {"id": 111},
                             "private": False, "visibility": "public"})
        env_url = GITHUB + "/environments/production"
        env = self.port.json(env_url)
        for rule in env["protection_rules"]:
            if rule["type"] == "required_reviewers":
                rule["prevent_self_review"] = True
        self.port.set(env_url, env)
        self.recovery_run(self.selected, run_number=1)

    def crash(self, missing=("handoff", "candidate")):
        self.record_artifacts(missing=missing)
        self.record_jobs(publisher="failure", emitter="failure")
        self.run(self.release, descriptor.FRONTCOMPOSER_RELEASE_WORKFLOW, "workflow_dispatch", conclusion="failure")

    def recovery_run(self, coordinate, *, run_number, previous=()):
        self.run(coordinate, recovery.WORKFLOW, "workflow_dispatch", status="in_progress", conclusion=None)
        path = run_url(coordinate)
        doc = self.port.json(path)
        doc["run_number"] = run_number
        self.port.set(path, doc)
        self.port.set(f"{ACTIONS}/runs/{coordinate.run_id}", doc)
        reviews = [{"state": "approved", "user": {"login": "release-owner", "id": 21},
                    "environments": [{"id": 55, "name": "production"}]}]
        environment = self.port.json(GITHUB + "/environments/production")
        reviews[0]["environments"][0]["id"] = environment["id"]
        self.port.set(f"{ACTIONS}/runs/{coordinate.run_id}/approvals", reviews)
        self.port.set(RUN_INDEX, {"workflow_runs": [doc, *previous], "total_count": 1 + len(previous)})
        self.selected = coordinate

    def record_ledger(self, *, update=None, producer=True, archive=None):
        self.run(VERIFY, verifier.STAGE_WORKFLOW, "workflow_run", conclusion="failure")
        verify_attempt, original_attempt = recovery.Attempt.of(VERIFY), recovery.Attempt.of(RELEASE)
        ledger = dict.fromkeys(recovery.LEDGER_MEMBERS)
        ledger.update(schema="frontcomposer.release-ledger-record.v2", candidate=CANDIDATE,
                      release_run={**original_attempt.projection(recovery.RELEASE_WORKFLOW), "conclusion": "failure"},
                      verification_run={**verify_attempt.projection(verifier.STAGE_WORKFLOW), "conclusion": "failure"},
                      quality_run={**recovery.Attempt.of(QUALITY).projection(".github/workflows/quality.yml"),
                                   "conclusion": "success"},
                      disposition=recovery.DISPOSITION, incident={"kind": recovery.DISPOSITION, "phase": "publisher"},
                      actors={"dispatching_actor": "dispatcher", "triggering_actor": "dispatcher", "environment": None},
                      published=False, manifest_verified=False, attestation_verified=False, published_bytes_verified=False,
                      repository_signatures_verified=False, publish_gate_variable="true", reported_conclusion="failure")
        evaluator = {"caller": {**self.stage_row["caller"], "commit": VERIFY.head_sha}, "reusable": None,
                     "actions": self.stage_row["actions"]}
        ledger["evaluator"] = {**evaluator, "definition_digest": verifier.canonical_digest(evaluator)}
        if update:
            update(ledger)
        raw = json.dumps(ledger, indent=3).encode()
        self.list_artifacts(VERIFY, [self.artifact(VERIFY, f"release-ledger-record-{verify_attempt.key}", 500,
            zip_bytes([(recovery.LEDGER_FILE, raw)]) if archive is None else archive)])
        jobs = [{"id": 511, "name": recovery.LEDGER_JOB, "run_id": VERIFY.run_id, "run_attempt": VERIFY.run_attempt,
                 "status": "completed", "conclusion": "failure", "started_at": START, "completed_at": CREATED,
                 "steps": [{"name": recovery.LEDGER_UPLOAD, "status": "completed",
                            "conclusion": "success" if producer else "skipped",
                            "started_at": START, "completed_at": CREATED}]}]
        self.port.set(run_url(VERIFY) + "/jobs?per_page=100", {"jobs": jobs, "total_count": len(jobs)})
        return verify_attempt, raw

    def clock(self):
        return self.now

    def reads(self):
        replay = self
        class EvidenceRead:
            def get(self, url, headers, limit):
                replay.before_read(url)
                dynamic = replay.github.get(url, drafts=True)
                if dynamic is not None:
                    assert headers["authorization"] == "Bearer " + TOKEN
                    return dynamic
                return replay.port.get(url, headers, limit)
        return Reads(EvidenceRead(), TOKEN, resolve_host=lambda _: ["8.8.8.8"])

    def prepare(self, *, verification=None, overrides=None):
        self.object(FRONT, VERIFIER_BASE, verifier.POLICY_PATH, data(self.stage_policy))
        self._render_objects()
        context = action.Recovery(self.selected, PIN, 101, 111, "dispatcher", 32, "dispatcher")
        if overrides:
            context = dataclasses.replace(context, **overrides)
        self.prepared = action.prepare(self.reads(), context, recovery.Attempt.of(self.release), verification,
                                       clock=self.clock)
        return self.prepared

    def signed(self, scope=None):
        doc = (scope or self.prepared.scope).document()
        return {"schema": clearance.RECEIPT_SCHEMA, **ISSUER, "decision": "approve", "scope": doc,
                "scope_sha256": digest(data(doc)), "issued_at": self.prepared.scope.prepared_at,
                "expires_at": timestamp(self.now + timedelta(minutes=10))}

    def security_branch(self, files):
        self.security_version += 1
        tip = f"{self.security_version:040x}"
        for path, raw in files.items():
            self.object(FRONT, tip, path, raw)
        # An empty branch still has an authenticated regular Git tree.
        self._objects.setdefault((FRONT, tip), {})
        self._render_objects()
        self.port.set(SECURITY_REF, {"ref": clearance.CLEARANCE_REF, "object": {"type": "commit", "sha": tip}})
        return tip

    def approve(self, receipt=None):
        raw = data(sign(self.signed())) if receipt is None else receipt
        self.security_branch({self.prepared.scope.path: raw, clearance.REVOCATIONS_PATH: data(LIVE)})
        return raw

    def write(self, *, transport=None):
        reads = self.reads()
        backend = store.Store(reads, transport or self.github.mutation_port(tag(self.selected, self.release)), WRITE_TOKEN)
        return action.preserve(reads, self.prepared, store=backend, clock=self.clock,
                               readback_reads=Reads(self.github.back_port(), BACK_TOKEN))

    def preserve(self, *, verification=None, overrides=None, transport=None):
        self.prepare(verification=verification, overrides=overrides)
        self.approve()
        return self.write(transport=transport)

    def readback(self, incident):
        return store.read_back(Reads(self.github.back_port(), BACK_TOKEN), incident)


def evidence(incident):
    return json.loads(dict(incident.assets)[recovery.DOCUMENT])


def github_inventory(incident):
    return json.loads(dict(incident.assets)["github-inventory.json"])


class IncidentRecoveryTests(unittest.TestCase):
    def test_crash_with_marker_and_zero_visible_bytes_preserves_new_immutable_prerelease(self):
        replay = IncidentReplay()
        replay.crash()
        retained = replay.port.routes[STORAGE].body
        incident = replay.preserve()
        doc = evidence(incident)
        self.assertEqual(doc["schema"], recovery.SCHEMA)
        self.assertEqual(doc["disposition"], recovery.DISPOSITION)
        self.assertEqual(len(doc["slots"]), 12)
        self.assertEqual(doc["candidate"], CANDIDATE)
        self.assertEqual(doc["slots"]["release_handoff"]["reason"], "not-produced")
        self.assertEqual(doc["slots"]["publication_started"]["status"], "present")
        self.assertEqual(doc["slots"]["ledger_observation"]["reason"], "not-recorded")
        self.assertEqual(dict(incident.assets)["publication-started.zip"], retained)
        inventory = json.loads(dict(incident.assets)["github-inventory.json"])
        self.assertEqual(inventory["external_effects"], "inconclusive")
        self.assertEqual(inventory["visible_external_effects"], "verified-absent")
        self.assertNotIn(TOKEN, str(inventory))
        self.assertNotIn(STORAGE, str(inventory))
        self.assertEqual(replay.prepared.scope.assets, incident.digests)
        self.assertEqual(replay.prepared.scope.tag, tag())
        self.assertEqual(replay.prepared.scope.visibility, "public")
        self.assertEqual(replay.github.create, 1)
        replay.readback(incident)

    def test_completed_timed_out_publisher_qualifies_when_inspection_is_inconclusive(self):
        replay = IncidentReplay()
        replay.crash(missing=("candidate", "handoff", "marker", "publisher"))
        replay.record_jobs(publisher="timed_out", emitter="failure")
        replay.run(RELEASE, descriptor.FRONTCOMPOSER_RELEASE_WORKFLOW, "workflow_dispatch", conclusion="timed_out")
        incident = replay.preserve()
        facts = github_inventory(incident)
        self.assertEqual(facts["release"]["publisher_conclusion"], "timed_out")
        self.assertEqual(facts["external_effects"], "inconclusive")
        self.assertNotEqual(facts["publication_started"], "present")

    def test_wrong_reusable_cannot_supply_a_marker_terminal_or_named_job_trigger(self):
        for field in ("path", "sha"):
            with self.subTest(field=field):
                replay = IncidentReplay()
                replay.crash()
                item = replay.port.json(run_url(RELEASE))
                item["referenced_workflows"][0][field] = OTHER
                replay.port.set(run_url(RELEASE), item)
                with self.assertRaisesRegex(ValueError, "did not establish Priority 1"):
                    replay.preserve()
                self.assertFalse(replay.github.calls)

    def test_explicit_historical_closure_contradiction_cannot_be_waived(self):
        replay = IncidentReplay()
        replay.object(FRONT, OTHER, descriptor.FRONTCOMPOSER_PUBLISH_WORKFLOW, b"wrong reviewed publisher")
        for unavailable_ci in (False, True):
            with self.subTest(unavailable_ci=unavailable_ci):
                if unavailable_ci:
                    replay.port.set(f"{ACTIONS}/artifacts/12/zip", status=403)
                with self.assertRaisesRegex(ValueError, "did not establish Priority 1"):
                    replay.preserve()
                self.assertFalse(replay.github.calls)
        replay.external_present()
        incident = replay.preserve()
        slots = evidence(incident)["slots"]
        self.assertEqual(slots["publication_started"]["status"], "quarantined")
        self.assertEqual(slots["publisher_evidence"]["status"], "quarantined")
        self.assertEqual(github_inventory(incident)["external_effects"], "present")

    def test_ci_copy_drift_quarantines_handoff_and_keeps_authenticated_independent_member(self):
        for copy_matches_declared_digest in (False, True):
            with self.subTest(copy_matches_declared_digest=copy_matches_declared_digest):
                replay = IncidentReplay()
                copy = replay.ci_raw.replace(b"\r\n", b"\n")
                self.assertNotEqual(copy, replay.ci_raw)
                if copy_matches_declared_digest:
                    handoff_doc = json.loads(replay.handoff)
                    handoff_doc["ci_handoff"]["evidence_sha256"] = digest(copy)
                    replay.handoff = data(handoff_doc)
                replay.record_artifacts(copy=copy)
                original_zip = replay.port.routes[f"{ACTIONS}/artifacts/90/zip"].body
                incident = replay.preserve()
                slots = evidence(incident)["slots"]
                self.assertEqual(slots["release_handoff"]["status"], "quarantined")
                self.assertEqual(slots["ci_handoff"]["status"], "present")
                self.assertEqual(dict(incident.assets)["release-verification-handoff.zip"], original_zip)
                self.assertEqual(dict(incident.assets)[fixed.CI_NAME], replay.ci_raw)
                self.assertEqual(github_inventory(incident)["ci_copy"]["sha256"], digest(copy))
                self.assertIn("ci-normative-copy-mismatch", github_inventory(incident)["problems"])

    def test_unreadable_ci_or_ledger_archives_keep_bounded_exact_transport_custody(self):
        for role in ("ci_handoff", "ledger_observation"):
            for archive, basis in ((b"not a zip", "archive-parse-failed"),
                                   (zip_bytes([("unexpected.json", b"{}")]), "archive-member-missing")):
                with self.subTest(role=role, basis=basis):
                    replay = IncidentReplay()
                    replay.record_artifacts(missing=("handoff",))
                    verification = None
                    if role == "ci_handoff":
                        replay.list_artifacts(CI, [replay.artifact(CI,
                            f"dependency-release-handoff-{CI.run_id}-{CI.run_attempt}", 12, archive)])
                    else:
                        replay.crash()
                        verification, _ = replay.record_ledger(archive=archive)
                    incident = replay.preserve(verification=verification)
                    self.assertEqual(evidence(incident)["slots"][role]["reason"], "not-recorded")
                    source = github_inventory(incident)["original_transport_archives"][role]
                    self.assertEqual(source["basis"], basis)
                    self.assertEqual(source["archive_sha256"], digest(archive))
                    self.assertEqual(source["observed_archive_sha256"], digest(archive))
                    self.assertEqual(base64.b64decode(source["archive_base64"]), archive)

    def test_failed_independent_ci_source_cannot_replace_the_earlier_copy(self):
        replay = IncidentReplay()
        raw = zip_bytes([(fixed.CI_NAME, b"invalid JSON from the independent source")])
        replay.port.set(f"{ACTIONS}/artifacts/12/zip", raw)
        incident = replay.preserve()
        self.assertEqual(dict(incident.assets)[fixed.CI_NAME], replay.ci_raw)
        self.assertEqual(evidence(incident)["slots"]["ci_handoff"]["status"], "quarantined")
        source = github_inventory(incident)["original_transport_archives"]["ci_handoff"]
        self.assertEqual(source["basis"], "member-json-parse-failed")
        self.assertEqual(base64.b64decode(source["archive_base64"]), raw)

    def test_wrong_workflow_pin_actor_main_stage_and_optional_clearance_hold_before_writes(self):
        for variant in ("workflow", "pin", "unauthorized", "main", "rows", "reusable", "stale-review",
                        "duplicate-review", "rerun"):
            with self.subTest(variant=variant):
                replay = IncidentReplay()
                replay.crash()
                overrides = None
                if variant == "workflow":
                    url = f"{ACTIONS}/runs/{RECOVERY.run_id}"
                    doc = replay.port.json(url)
                    doc["path"] = verifier.STAGE_WORKFLOW
                    replay.port.set(url, doc)
                if variant == "pin":
                    overrides = {"builds_sha": "main"}
                if variant == "unauthorized":
                    replay.stage_policy.update(release_owner_logins=["release-owner"], release_owner_user_ids=None)
                if variant == "main":
                    replay.port.set(GITHUB + "/git/ref/heads/main", {"ref": "refs/heads/main", "object": {
                        "type": "commit", "sha": OTHER}})
                if variant in ("rows", "reusable"):
                    active = replay.stage_policy["evaluator_authorizations"]["incident_recovery"]
                    if variant == "rows":
                        active.append(active[0])
                    else:
                        active[0]["reusable"] = {"commit": PIN}
                if variant in ("stale-review", "duplicate-review"):
                    url = f"{ACTIONS}/runs/{RECOVERY.run_id}/approvals"
                    reviews = replay.port.json(url)
                    if variant == "stale-review":
                        reviews[0]["environments"][0]["id"] += 1
                    else:
                        reviews.append(reviews[0])
                    replay.port.set(url, reviews)
                if variant == "rerun":
                    overrides = {"run": Coordinate(RECOVERY.run_id, 2, RECOVERY.head_sha)}
                with self.assertRaises((ValueError, KeyError)):
                    replay.preserve(overrides=overrides)
                self.assertEqual(replay.github.calls, [])

    def test_live_main_and_approval_rechecked_immediately_before_reservation(self):
        for variant in ("main", "approval", "visibility"):
            with self.subTest(variant=variant):
                replay = IncidentReplay()
                replay.crash()
                replay.prepare()
                replay.approve()
                def change(url):
                    if url != RUN_INDEX:
                        return
                    if variant == "main":
                        replay.port.set(GITHUB + "/git/ref/heads/main", {"ref": "refs/heads/main", "object": {
                            "type": "commit", "sha": OTHER}})
                    elif variant == "approval":
                        replay.port.set(f"{ACTIONS}/runs/{RECOVERY.run_id}/approvals", [])
                    else:
                        replay.port.set(REPO, {"id": 101, "full_name": action.SLUG, "owner": {"id": 111},
                                               "private": True, "visibility": "private"})
                replay.before_read = change
                with self.assertRaises(ValueError):
                    replay.write()
                self.assertFalse(replay.github.calls)

    def test_missing_artifact_alone_and_full_compliance_cannot_be_preserved(self):
        for compliant in (False, True):
            with self.subTest(compliant=compliant):
                replay = IncidentReplay()
                if compliant:
                    replay.external_present()
                else:
                    replay.record_artifacts(missing=("candidate", "marker", "publisher", "handoff"))
                    replay.record_jobs(publisher="skipped", emitter="failure")
                    replay.run(RELEASE, descriptor.FRONTCOMPOSER_RELEASE_WORKFLOW, "workflow_dispatch", conclusion="failure")
                with self.assertRaisesRegex(ValueError, "did not establish Priority 1"):
                    replay.preserve()
                self.assertFalse(replay.github.calls)

    def test_malformed_digest_expired_and_unavailable_have_distinct_custody(self):
        replay = IncidentReplay()
        replay.crash(missing=("handoff",))
        artifacts = replay.port.json(list_url(RELEASE))
        candidate, _, publisher = artifacts["artifacts"]
        replay.port.set(f"{ACTIONS}/artifacts/{candidate['id']}/zip", b"not an authorized ZIP")
        publisher["expired"] = True
        replay.port.set(list_url(RELEASE), artifacts)
        incident = replay.preserve()
        slots = evidence(incident)["slots"]
        self.assertEqual(slots["publication_candidate"]["status"], "quarantined")
        self.assertEqual(dict(incident.assets)["publication-candidate.zip"], b"not an authorized ZIP")
        self.assertEqual(slots["descriptor"]["reason"], "not-recorded")
        self.assertEqual(slots["publisher_evidence"]["reason"], "expired")
        self.assertEqual(slots["manifest"]["reason"], "expired")
        replay.readback(incident)
        replay = IncidentReplay()
        replay.crash(missing=("handoff",))
        replay.port.set(f"{ACTIONS}/artifacts/86/zip", status=403)
        incident = replay.preserve()
        self.assertEqual(evidence(incident)["slots"]["publication_candidate"]["reason"], "api-unavailable")
        self.assertNotIn("publication-candidate.zip", dict(incident.assets))

    def test_original_candidate_disagreement_blocks_preservation(self):
        replay = IncidentReplay()
        replay.crash()
        original = json.loads(handoff.authenticate_marker_archive(replay.scenario.marker_archive,
                                                                  digest(replay.scenario.marker_archive))[0])
        marker = zip_bytes([(handoff.PUBLICATION_STARTED_NAME, data({**original, "candidate": OTHER}))])
        listing = replay.port.json(list_url(RELEASE))["artifacts"]
        listing[0] = replay.artifact(RELEASE, listing[0]["name"], 88, marker, storage=STORAGE)
        replay.list_artifacts(RELEASE, listing)
        with self.assertRaisesRegex(ValueError, "candidate identities disagree"):
            replay.preserve()
        self.assertFalse(replay.github.calls)

    def test_qualifying_original_release_rerun_does_not_require_rerun_approvals_or_ledger(self):
        replay = IncidentReplay()
        replay.release = Coordinate(RELEASE.run_id, 2, RELEASE.head_sha)
        replay.crash(missing=("handoff", "candidate", "publisher", "marker"))
        # Prior attempt artifacts cannot be promoted to the rerun.
        original = json.loads(handoff.authenticate_marker_archive(replay.scenario.marker_archive,
                                                                  digest(replay.scenario.marker_archive))[0])
        original["release_run"]["run_attempt"] = 2
        marker = zip_bytes([(handoff.PUBLICATION_STARTED_NAME, data(original))])
        replay.list_artifacts(replay.release, [replay.artifact(
            replay.release, "publication-started-40-2", 100, marker)])
        incident = replay.preserve()
        self.assertEqual(evidence(incident)["release_run"]["run_attempt"], 2)
        self.assertEqual(incident.tag, tag(release=replay.release))
        self.assertEqual(evidence(incident)["slots"]["publication_started"]["status"], "present")

    def test_optional_ledger_original_bytes_and_attempt_binding(self):
        replay = IncidentReplay()
        replay.crash()
        verify_attempt, raw = replay.record_ledger()
        incident = replay.preserve(verification=verify_attempt)
        self.assertEqual(evidence(incident)["slots"]["ledger_observation"]["status"], "present")
        self.assertEqual(dict(incident.assets)[recovery.LEDGER_FILE], raw)
        self.assertEqual(github_inventory(incident)["verification"]["run_id"], VERIFY.run_id)

    def test_unrelated_or_malformed_ledger_is_quarantined_without_claiming_relationship(self):
        broken = (
            ("other-release", lambda doc: doc["release_run"].update(run_id=777)),
            ("other-attempt", lambda doc: doc["verification_run"].update(run_attempt=2)),
            ("bad-actors", lambda doc: doc["actors"].update(dispatching_actor="unrelated")),
            ("bad-environment", lambda doc: doc.update(environment_protection={"name": "production"})),
            ("bad-quality", lambda doc: doc["quality_run"].update(workflow_path=".github/workflows/other.yml")),
            ("bad-flags-and-candidate", lambda doc: doc.update(attestation_verified=1, candidate=OTHER)),
            ("no-upload-proof", None),
        )
        for variant, update in broken:
            with self.subTest(variant=variant):
                replay = IncidentReplay()
                replay.crash()
                attempt, raw = replay.record_ledger(update=update, producer=variant != "no-upload-proof")
                incident = replay.preserve(verification=attempt)
                self.assertEqual(evidence(incident)["slots"]["ledger_observation"]["status"], "quarantined")
                self.assertEqual(dict(incident.assets)[recovery.LEDGER_FILE], raw)
                inventory = github_inventory(incident)
                self.assertIsNone(inventory["verification"])
                self.assertEqual(inventory["verification_selection"]["run_id"], VERIFY.run_id)
                self.assertNotIn("ledger", inventory["candidate_claim_sources"])

    def test_reserved_or_incomplete_inventory_denies_without_writes(self):
        for variant in ("ref", "draft", "partial-runs", "partial-refs"):
            with self.subTest(variant=variant):
                replay = IncidentReplay()
                replay.crash()
                if variant == "ref":
                    ref = "refs/tags/" + tag()
                    replay.github.refs[ref] = {"ref": ref, "object": {"type": "commit", "sha": OTHER}}
                if variant == "draft":
                    replay.github.releases[42] = {"id": 42, "tag_name": tag(), "draft": True}
                if variant == "partial-runs":
                    replay.port.set(RUN_INDEX, {"workflow_runs": [], "total_count": 3})
                if variant == "partial-refs":
                    replay.github.get = mock.Mock(wraps=replay.github.get)
                    default = replay.github.get._mock_wraps
                    replay.github.get.side_effect = lambda url, **kwargs: (
                        publication.Response(200, {"Link": '<untrusted>; rel="next"'}, b"[]")
                        if url == ref_prefix() else default(url, **kwargs))
                with self.assertRaises(ValueError):
                    replay.preserve()
                self.assertFalse(replay.github.calls)

    def test_upload_finalize_and_crash_stop_at_reserved_key_and_later_run_accounts_for_all_attempts(self):
        for failed, error in ((1, 422), (2, "crash"), (3, 403), (4, 404)):
            with self.subTest(failed=failed, error=error):
                replay = IncidentReplay()
                replay.crash()
                replay.github.failure = (failed, error)
                with self.assertRaises((OSError, ValueError)):
                    replay.preserve()
                self.assertEqual(len(replay.github.calls), failed)
                self.assertFalse(any(method in ("DELETE", "PUT") for method, *_ in replay.github.calls))
                before = data(replay.github.releases.get(5001))
                prior = replay.port.json(run_url(RECOVERY))
                prior.update(status="completed", conclusion="failure")
                replay.port.set(run_url(RECOVERY), prior)
                replay.github.failure = None
                later = Coordinate(82, 1, RECOVERY.head_sha)
                replay.recovery_run(later, run_number=2, previous=(prior,))
                incident = replay.preserve()
                index = json.loads(dict(incident.assets)["prior-recovery-inventory.json"])
                self.assertEqual(len(index["attempts"]), 1)
                original = index["attempts"][0]
                self.assertEqual(original["key"], "81-1")
                self.assertEqual(original["run"]["conclusion"], "failure")
                self.assertEqual(original["ref"] is not None, failed > 1)
                self.assertEqual(original["release"] is not None, failed > 2)
                if failed > 2:
                    self.assertTrue(original["release"]["draft"])
                    self.assertEqual(data(replay.github.releases[5001]), before)
                self.assertEqual(incident.tag, tag(later))
                replay.readback(incident)

    def test_incomplete_upload_or_finalize_and_read_back_metadata_never_pass(self):
        for change in ("extra", "altered", "mutable", "draft", "tag", "draft-drift", "finalize-error"):
            with self.subTest(change=change):
                replay = IncidentReplay()
                replay.crash()
                if change == "draft-drift":
                    replay.github.corrupt_draft_bytes = True
                    with self.assertRaisesRegex(ValueError, "release bytes differ"):
                        replay.preserve()
                    self.assertTrue(replay.github.releases[5001]["draft"])
                    continue
                if change == "finalize-error":
                    port = replay.github.mutation_port(tag())
                    class RejectFinalize:
                        def request(self, method, url, headers, body):
                            if method == "PATCH":
                                replay.github.calls.append((method, url, body))
                                return replay.github.reply(status=422)
                            return port.request(method, url, headers, body)
                    with self.assertRaisesRegex(ValueError, "partial state retained"):
                        replay.preserve(transport=RejectFinalize())
                    self.assertEqual(sum(call[0] == "PATCH" for call in replay.github.calls), 1)
                    self.assertTrue(replay.github.releases[5001]["draft"])
                    continue
                port = replay.github.mutation_port(tag())
                acknowledgments = []

                class DriftAfterFinalize:
                    def request(self, method, url, headers, body):
                        response = port.request(method, url, headers, body)
                        if method != "PATCH":
                            return response
                        acknowledgments.append(response.status)
                        release = replay.github.releases[5001]
                        if change == "extra":
                            replay.github.assets[5001].append({"id": 9999, "name": "extra.json",
                                                               "size": 1, "state": "uploaded"})
                        if change == "altered":
                            replay.github.bodies[6000] = b"x" * len(replay.github.bodies[6000])
                        if change == "mutable":
                            release["immutable"] = False
                        if change == "draft":
                            release["draft"] = True
                        if change == "tag":
                            replay.github.refs["refs/tags/" + tag()]["object"]["sha"] = OTHER
                        return response

                with self.assertRaises(ValueError):
                    replay.preserve(transport=DriftAfterFinalize())
                self.assertEqual(acknowledgments, [200])
                self.assertEqual(replay.github.calls[-1][:2], ("PATCH", GITHUB + "/releases/5001"))
                self.assertEqual(len(replay.github.calls), len(replay.prepared.incident.assets) + 3)
                self.assertEqual(replay.github.back_reads[0], incident_read_url())

    def test_draft_or_tag_drift_after_first_upload_prevents_any_further_write(self):
        for variant in ("draft-became-immutable", "tag-moved", "tag-replaced-with-annotation"):
            with self.subTest(variant=variant):
                replay = IncidentReplay()
                replay.crash()
                port = replay.github.mutation_port(tag())
                class DriftAfterFirstUpload:
                    def request(self, method, url, headers, body):
                        response = port.request(method, url, headers, body)
                        if url.startswith("https://uploads.github.com/"):
                            if variant == "draft-became-immutable":
                                replay.github.releases[5001]["immutable"] = True
                            elif variant == "tag-moved":
                                replay.github.refs["refs/tags/" + tag()]["object"]["sha"] = OTHER
                            else:
                                replay.github.refs["refs/tags/" + tag()]["object"]["type"] = "tag"
                        return response
                with self.assertRaises(ValueError):
                    replay.preserve(transport=DriftAfterFirstUpload())
                self.assertEqual(len(replay.github.calls), 3)
                self.assertEqual(len(replay.github.assets[5001]), 1)

    def test_hosted_composite_uses_closed_runner_context_and_has_no_privilege_adapter(self):
        import yaml
        composite = yaml.safe_load((ROOT.parent / "preserve-release-incident/action.yml").read_bytes())
        self.assertEqual(set(composite["inputs"]), {"release-coordinates", "verification-coordinates"})
        step = composite["runs"]["steps"][0]
        self.assertEqual(step["run"], 'python3 -IB "$GITHUB_ACTION_PATH/../split-publication/incident_recovery_action.py"')
        with tempfile.TemporaryDirectory() as path:
            event = Path(path) / "event.json"
            output = Path(path) / "output.txt"
            event.write_bytes(data({"ref": "main", "repository": {"id": 101, "full_name": action.SLUG,
                "owner": {"id": 111}}, "sender": {"login": "dispatcher", "id": 32}, "inputs": {
                "release_run_id": "40", "release_run_attempt": "1"}}))
            environment = {"GITHUB_SERVER_URL": "https://github.com", "GITHUB_API_URL": "https://api.github.com",
                "GITHUB_REPOSITORY": action.SLUG, "GITHUB_WORKFLOW_REF": f"{action.SLUG}/{recovery.WORKFLOW}@refs/heads/main",
                "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "workflow_dispatch",
                "RECOVERY_ACTION_REPOSITORY": "Hexalith/Hexalith.Builds", "RUNNER_ENVIRONMENT": "github-hosted",
                "RUNNER_OS": "Linux", "ImageOS": "ubuntu24", "GITHUB_WORKFLOW_SHA": VERIFIER_HEAD,
                "GITHUB_SHA": VERIFIER_HEAD, "GITHUB_EVENT_PATH": str(event), "GITHUB_REPOSITORY_ID": "101",
                "GITHUB_REPOSITORY_OWNER_ID": "111", "GITHUB_ACTOR_ID": "32", "GITHUB_ACTOR": "dispatcher",
                "GITHUB_TRIGGERING_ACTOR": "dispatcher", "GITHUB_RUN_ID": "81", "GITHUB_RUN_ATTEMPT": "1",
                "RECOVERY_ACTION_REF": PIN, "RECOVERY_RELEASE_COORDINATES": '{"run_id":40,"run_attempt":1}',
                "RECOVERY_VERIFICATION_COORDINATES": "", "RECOVERY_GITHUB_TOKEN": TOKEN, "GITHUB_OUTPUT": str(output)}
            self.assertEqual(action.contexts(environment)[0].run, RECOVERY)
            with self.assertRaises(ValueError):
                action.contexts({**environment, "RECOVERY_RELEASE_COORDINATES": '{"run_id":40,"run_attempt":1,"clearance":true}'})
            with self.assertRaises(ValueError):
                action.contexts({**environment, "GITHUB_EVENT_NAME": "push"})
            with mock.patch.dict(action.os.environ, environment, clear=True), mock.patch.object(
                    action, "prepare") as prepare, mock.patch.object(action, "preserve") as preserve, mock.patch.object(
                    action, "Store") as writer:
                self.assertEqual(action.main(), 1)
                prepare.assert_not_called()
                preserve.assert_not_called()
                writer.assert_not_called()
            self.assertEqual(output.read_text(), 'result={"status":"incomplete"}\n')
