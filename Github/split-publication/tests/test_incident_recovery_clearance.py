"""Live Security receipt checks with signed fixtures and exact mutation prefixes."""

from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import incident_clearance as clearance
import incident_recovery as recovery
import incident_recovery_action as action
import incident_recovery_store as store
from post_release import POLICY_PATH
from post_release_reads import Coordinate
from test_incident_recovery import (ACTIONS, FRONT, GITHUB, ISSUER, LIVE, OTHER, RECOVERY, REFS, REPO, SECURITY_REF,
                                    TRUST, VERIFIER_BASE, WRITE_TOKEN, IncidentReplay, data, digest, evidence,
                                    incident_read_url, sign, tag, timestamp)


REVOCATIONS = clearance.REVOCATIONS_PATH
APPROVALS = f"{ACTIONS}/runs/{RECOVERY.run_id}/approvals"
MAIN = GITHUB + "/git/ref/heads/main"


def fixture(*, private=False):
    replay = IncidentReplay()
    replay.crash()
    if private:
        repo = replay.port.json(REPO)
        replay.port.set(REPO, {**repo, "private": True, "visibility": "private"})
    replay.prepare()
    return replay


def malformed_signature(receipt):
    former = receipt["signature"]
    return data({**receipt, "signature": ("A" if former[0] != "A" else "B") + former[1:]})


class IncidentClearanceTests(unittest.TestCase):
    def test_prepared_document_and_quarantined_bytes_are_signed_once_and_read_back_independently(self):
        replay = IncidentReplay()
        replay.crash(missing=("handoff",))
        captured = b"quarantined absolute fixture bytes"
        replay.port.set(f"{ACTIONS}/artifacts/86/zip", captured)
        with mock.patch.object(action, "collect", wraps=action.collect) as collect:
            packet = replay.prepare()
            self.assertFalse(replay.github.calls)
            self.assertEqual(evidence(packet.incident)["observed_at"], packet.scope.prepared_at)
            self.assertEqual(evidence(packet.incident)["slots"]["publication_candidate"]["status"], "quarantined")
            self.assertEqual(dict(packet.incident.assets)["publication-candidate.zip"], captured)
            self.assertEqual(packet.scope.recovery_closure_sha256, replay.active["closure_digest"])
            replay.now += timedelta(minutes=5)
            signed = replay.signed()
            signed["issued_at"] = timestamp(replay.now)
            replay.approve(data(sign(signed)))
            incident = replay.write()
            self.assertIs(incident, packet.incident)
            collect.assert_called_once()
        self.assertEqual(replay.github.calls[0][:2], ("POST", REFS))
        self.assertEqual(replay.github.calls[1][:2], ("POST", GITHUB + "/releases"))
        for request, (name, raw) in zip(replay.github.calls[2:-1], sorted(incident.assets), strict=True):
            self.assertEqual(request, ("POST", f"{store.UPLOADS}/5001/assets?name={name}", raw))
        self.assertEqual(replay.github.calls[-1][:2], ("PATCH", GITHUB + "/releases/5001"))
        self.assertEqual(replay.github.back_reads[0], incident_read_url())
        status_reads = [headers for _, url, headers, _ in replay.port.recorded if url == SECURITY_REF]
        self.assertEqual(len(status_reads), 2 * (1 + len(replay.github.calls)))
        self.assertTrue(all(headers["cache-control"] == "no-cache" for headers in status_reads))

    def test_writer_cannot_run_without_a_separate_read_only_verifier(self):
        replay = fixture()
        replay.approve()
        reads = replay.reads()
        writer = store.Store(reads, replay.github.mutation_port(tag()), WRITE_TOKEN)
        with self.assertRaisesRegex(TypeError, "readback_reads"):
            action.preserve(reads, replay.prepared, store=writer, clock=replay.clock)
        with self.assertRaisesRegex(ValueError, "separate read-only verifier"):
            action.preserve(reads, replay.prepared, store=writer, clock=replay.clock, readback_reads=reads)
        self.assertEqual(replay.github.calls, [])

    def test_verifier_inherits_system_root_but_not_node_preloads_or_credentials(self):
        replay = fixture()
        signed = replay.signed()
        receipt = sign(signed)
        for system_root in ({}, {"SystemRoot": r"C:\Windows"}):
            with self.subTest(system_root=system_root):
                environment = {"PATH": "fixture-path", **system_root, "NODE_OPTIONS": "--require fixture",
                               "GITHUB_TOKEN": "fixture-secret"}
                with mock.patch.dict(clearance.os.environ, environment, clear=True), mock.patch.object(
                        clearance.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
                    clearance._signature(TRUST["keys"][0]["public_key"], signed, receipt["signature"])
                self.assertEqual(run.call_args.kwargs["env"], {"PATH": "fixture-path", **system_root})

    def test_signed_receipt_cannot_change_any_scope_member(self):
        changes = {
            "host": ("github_host", "git.example.invalid"),
            "slug": ("repository_slug", "Hexalith/Other"),
            "repo": ("repository_id", 202),
            "owner": ("owner_id", 222),
            "class": ("audience.class", "restricted-custody"),
            "visibility": ("audience.visibility", "private"),
            "original-repository": ("release_run.repository", "github.com/hexalith/other"),
            "original-workflow": ("release_run.workflow_path", ".github/workflows/other.yml"),
            "original-run": ("release_run.run_id", 42),
            "original-attempt": ("release_run.run_attempt", 2),
            "recovery-repository": ("recovery_run.repository", "github.com/hexalith/other"),
            "recovery-workflow": ("recovery_run.workflow_path", ".github/workflows/other.yml"),
            "recovery-run": ("recovery_run.run_id", 82),
            "recovery-attempt": ("recovery_run.run_attempt", 2),
            "recovery-head": ("recovery_head", OTHER),
            "recovery-closure": ("recovery_closure_sha256", "a" * 64),
            "candidate": ("candidate", OTHER),
            "tag": ("tag", tag(Coordinate(82, 1, RECOVERY.head_sha))),
            "prepared-at": ("prepared_at", "2026-12-06T12:29:59Z"),
        }
        asset_changes = {
            "omit": lambda rows: rows.pop(),
            "omit-generated-document": lambda rows: rows.remove(next(r for r in rows if r["name"] == recovery.DOCUMENT)),
            "alter-generated-document": lambda rows: next(r for r in rows if r["name"] == recovery.DOCUMENT).update(
                sha256="d" * 64),
            "name-alias": lambda rows: rows[0].update(name=rows[0]["name"].upper()),
            "duplicate-name": lambda rows: rows.append(dict(rows[0])),
            "case-collision": lambda rows: rows.append({**rows[0], "name": rows[0]["name"].upper()}),
            "size": lambda rows: rows[0].update(size=rows[0]["size"] + 1),
            "same-size-bytes": lambda rows: rows[0].update(sha256=digest(b"x" * rows[0]["size"])),
            "unsorted": lambda rows: rows.reverse(),
            "extra": lambda rows: rows.append({"name": "zz-other.json", "size": 1, "sha256": digest(b"z")}),
        }
        for variant in (*changes, *asset_changes, "extra-scope"):
            with self.subTest(variant=variant):
                replay = fixture()
                signed = replay.signed()
                scope = signed["scope"]
                if variant in changes:
                    path, value = changes[variant]
                    target = scope
                    parts = path.split(".")
                    for part in parts[:-1]:
                        target = target[part]
                    target[parts[-1]] = value
                elif variant in asset_changes:
                    asset_changes[variant](scope["assets"])
                else:
                    scope["unreviewed"] = True
                signed["scope_sha256"] = digest(data(scope))
                replay.approve(data(sign(signed)))
                with self.assertRaises(ValueError):
                    replay.write()
                self.assertEqual(replay.github.calls, [])

    def test_receipt_must_be_closed_canonical_current_approved_and_signed(self):
        for variant in ("signature", "boolean", "duplicate-fields", "noncanonical", "unknown-issuer", "unknown-key",
                        "wrong-key", "denial", "stale-digest", "future", "preparation", "expires-now",
                        "long-lived", "extra-receipt", "extra-signed", "missing-ref", "missing-status", "missing-receipt"):
            with self.subTest(variant=variant):
                replay = fixture()
                signed = replay.signed()
                issue = replay.now
                if variant == "preparation":
                    signed["issued_at"] = timestamp(issue - timedelta(seconds=1))
                elif variant == "future":
                    signed["issued_at"] = timestamp(issue + timedelta(seconds=1))
                elif variant == "expires-now":
                    replay.now += timedelta(minutes=10)
                elif variant == "long-lived":
                    signed["expires_at"] = timestamp(issue + timedelta(minutes=30, seconds=1))
                elif variant == "denial":
                    signed["decision"] = "deny"
                elif variant == "stale-digest":
                    signed["scope_sha256"] = "a" * 64
                elif variant == "unknown-key":
                    signed["key_id"] = "other-key"
                elif variant == "unknown-issuer":
                    signed["issuer"] = "other-issuer"
                elif variant == "extra-signed":
                    signed["display_note"] = "not in the contract"
                receipt = sign(signed, "42" * 32) if variant == "wrong-key" else sign(signed)
                raw = data(receipt)
                if variant == "signature":
                    raw = malformed_signature(receipt)
                elif variant == "boolean":
                    raw = b"true"
                elif variant == "duplicate-fields":
                    raw = b'{"signature":"duplicate",' + raw[1:]
                elif variant == "noncanonical":
                    raw += b"\n"
                elif variant == "extra-receipt":
                    raw = data({**receipt, "notes": []})
                files = {replay.prepared.scope.path: raw, REVOCATIONS: data(LIVE)}
                if variant == "missing-status":
                    del files[REVOCATIONS]
                elif variant == "missing-receipt":
                    del files[replay.prepared.scope.path]
                replay.security_branch(files)
                if variant == "missing-ref":
                    replay.port.set(SECURITY_REF, status=404)
                with self.assertRaises(ValueError):
                    replay.write()
                self.assertEqual(replay.github.calls, [])

    def test_issuer_roots_are_closed_and_come_only_from_the_authorized_first_parent(self):
        alternatives = ("missing-policy-trust", "receipt-branch", "head-only", "sibling-file")
        for variant in (*alternatives, "extra", "duplicate", "key-alias", "invalid-key", "duplicate-members"):
            with self.subTest(variant=variant):
                replay = fixture()
                policy = json.loads(data(replay.stage_policy))
                trust = policy[clearance.TRUST_MEMBER]
                raw = replay.approve()
                if variant in alternatives:
                    replacement = data(policy)
                    del policy[clearance.TRUST_MEMBER]
                    if variant == "receipt-branch":
                        replay.security_branch({replay.prepared.scope.path: raw, REVOCATIONS: data(LIVE),
                                                POLICY_PATH: replacement})
                    if variant == "head-only":
                        replay.object(FRONT, RECOVERY.head_sha, POLICY_PATH, replacement)
                    if variant == "sibling-file":
                        replay.object(FRONT, VERIFIER_BASE, ".github/incident-clearance-trust.json", data(trust))
                if variant == "extra":
                    trust["unexpected"] = True
                if variant == "duplicate":
                    trust["keys"].append(dict(trust["keys"][0]))
                if variant == "key-alias":
                    trust["keys"].append({**trust["keys"][0], "key_id": "ed25519-2"})
                if variant == "invalid-key":
                    trust["keys"][0]["public_key"] = "not-an-ed25519-key"
                raw_policy = data(policy)
                if variant == "duplicate-members":
                    raw_trust = data(trust)
                    raw_policy = raw_policy.replace(raw_trust, b'{"schema":"duplicate",' + raw_trust[1:], 1)
                replay.object(FRONT, VERIFIER_BASE, POLICY_PATH, raw_policy)
                replay._render_objects()
                with self.assertRaises(ValueError):
                    replay.write()
                self.assertEqual(replay.github.calls, [])

    def test_all_live_denials_stop_at_the_exact_reserve_draft_upload_or_finalize_prefix(self):
        qualified = fixture()
        raw = qualified.approve()
        qualified.write()
        expected = qualified.github.calls
        signed = qualified.signed()
        bad_signature = malformed_signature(json.loads(raw))
        replacement = data(sign({**signed, "expires_at": timestamp(qualified.now + timedelta(minutes=20))}))
        attempt_revoked = data(sign({**signed, "decision": "revoked"}))
        variants = ("missing-ref", "unreadable-ref", "missing-receipt", "missing-status", "malformed-receipt",
                    "malformed-status", "invalid-signature", "expired", "key-revoked", "attempt-revoked",
                    "replaced", "audience", "review", "main")
        # Ed25519 verification is a pure deterministic check; invoke the real Node verifier
        # once per distinct (public_key, canonical_payload, signature) tuple across the matrix.
        real_signature = clearance._signature
        verified_signatures = {}

        def cached_signature(public_key, payload, signature):
            key = (public_key, clearance.canonical_bytes(payload), signature)
            if key not in verified_signatures:
                try:
                    real_signature(public_key, payload, signature)
                    verified_signatures[key] = None
                except Exception as error:
                    verified_signatures[key] = error
            outcome = verified_signatures[key]
            if outcome is not None:
                raise outcome

        with mock.patch.object(clearance, "_signature", side_effect=cached_signature):
            for boundary in range(len(expected)):
                for variant in variants:
                    with self.subTest(variant=variant, boundary=boundary):
                        replay = fixture()
                        replay.approve(raw)
                        observed = 0
                        changed = False

                        def lose_authority(url):
                            nonlocal observed, changed
                            if url == SECURITY_REF:
                                observed += 1
                                if observed <= 2:
                                    return
                            if observed < 2 or changed or len(replay.github.calls) != boundary:
                                return
                            changed = True
                            files = {replay.prepared.scope.path: raw, REVOCATIONS: data(LIVE)}
                            if variant in ("missing-ref", "unreadable-ref"):
                                replay.port.set(SECURITY_REF, status=404 if variant == "missing-ref" else 503)
                            elif variant == "missing-receipt":
                                del files[replay.prepared.scope.path]
                                replay.security_branch(files)
                            elif variant == "missing-status":
                                del files[REVOCATIONS]
                                replay.security_branch(files)
                            elif variant in ("malformed-receipt", "invalid-signature", "replaced", "attempt-revoked"):
                                files[replay.prepared.scope.path] = {
                                    "malformed-receipt": b'{"broken":', "invalid-signature": bad_signature,
                                    "replaced": replacement, "attempt-revoked": attempt_revoked,
                                }[variant]
                                replay.security_branch(files)
                            elif variant in ("malformed-status", "key-revoked"):
                                files[REVOCATIONS] = (b'{"revoked_keys":[]}' if variant == "malformed-status" else
                                                      data({**LIVE, "revoked_keys": [ISSUER]}))
                                replay.security_branch(files)
                            elif variant == "expired":
                                replay.now += timedelta(minutes=10)
                            elif variant == "audience":
                                repo = replay.port.json(REPO)
                                replay.port.set(REPO, {**repo, "private": True, "visibility": "private"})
                            elif variant == "review":
                                replay.port.set(APPROVALS, [])
                            else:
                                replay.port.set(MAIN, {"ref": "refs/heads/main",
                                                       "object": {"type": "commit", "sha": OTHER}})

                        replay.before_read = lose_authority
                        with self.assertRaises(ValueError):
                            replay.write()
                        self.assertTrue(changed)
                        self.assertEqual(replay.github.calls, expected[:boundary])
                        self.assertEqual(len(replay.github.refs), int(boundary >= 1))
                        self.assertEqual(len(replay.github.releases), int(boundary >= 2))
                        self.assertEqual(len(replay.github.bodies), max(0, boundary - 2))
                        if boundary >= 2:
                            self.assertTrue(replay.github.releases[5001]["draft"])

    def test_live_ref_must_still_name_the_single_snapshot(self):
        replay = fixture()
        raw = replay.approve()
        first_tip = replay.port.json(SECURITY_REF)
        replay.approve(raw)
        second_tip = replay.port.json(SECURITY_REF)
        replay.port.set(SECURITY_REF, first_tip)
        seen = 0

        def move_ref_at_confirmation(url):
            nonlocal seen
            if url == SECURITY_REF:
                seen += 1
                if seen == 2:
                    replay.port.set(SECURITY_REF, second_tip)

        replay.before_read = move_ref_at_confirmation
        with self.assertRaisesRegex(ValueError, "ref changed during verification"):
            replay.write()
        self.assertEqual(replay.github.calls, [])

    def test_drift_during_clearance_or_final_asset_reads_cannot_extend_the_write_prefix(self):
        qualified = fixture(private=True)
        raw = qualified.approve()
        qualified.write()
        expected = qualified.github.calls
        finalize = len(expected) - 1
        variants = (("audience", 0), ("audience", 1), ("audience", 2), ("audience", finalize),
                    ("occupied-ref", 0), ("occupied-draft", 1), ("tag-retargeted", 1),
                    ("draft-retargeted", 2), ("draft-retargeted", finalize), ("unsigned-asset", finalize),
                    ("asset-added-during-readback", finalize), ("late-expiry", finalize), ("late-revocation", finalize))
        for variant, boundary in variants:
            with self.subTest(variant=variant, boundary=boundary):
                replay = fixture(private=True)
                replay.approve(raw)
                signatures = 0
                drift_states = []
                verify_signature = clearance._signature

                def backend_state():
                    return deepcopy((replay.github.refs, replay.github.releases, replay.github.assets, replay.github.bodies))

                def inject_drift():
                    ref = "refs/tags/" + tag()
                    if variant == "audience":
                        repo = replay.port.json(REPO)
                        replay.port.set(REPO, {**repo, "private": False, "visibility": "public"})
                    elif variant == "occupied-ref":
                        replay.github.refs[ref] = {"ref": ref, "object": {"type": "commit", "sha": OTHER}}
                    elif variant == "occupied-draft":
                        replay.github.releases[5999] = {"id": 5999, "tag_name": tag(), "draft": True}
                    elif variant == "tag-retargeted":
                        replay.github.refs[ref]["object"]["sha"] = OTHER
                    elif variant == "draft-retargeted":
                        replay.github.releases[5001]["target_commitish"] = OTHER
                    elif variant in ("unsigned-asset", "asset-added-during-readback"):
                        replay.github.assets[5001].append({"id": 9999, "name": "unsigned.json",
                                                           "size": 1, "state": "uploaded"})
                    elif variant == "late-expiry":
                        replay.now += timedelta(minutes=10)
                    else:
                        replay.security_branch({replay.prepared.scope.path: raw,
                                                REVOCATIONS: data({**LIVE, "revoked_keys": [ISSUER]})})
                    drift_states.append(backend_state())

                def drift_while_reading(url):
                    target = (url.startswith(GITHUB + "/releases/assets/")
                              if variant == "asset-added-during-readback" else url == REPO)
                    if target and not drift_states:
                        inject_drift()

                def drift_after_signature(*args):
                    nonlocal signatures
                    verify_signature(*args)
                    signatures += 1
                    if signatures > 1 and len(replay.github.calls) == boundary:
                        if variant in ("asset-added-during-readback", "late-expiry", "late-revocation"):
                            replay.before_read = drift_while_reading
                        else:
                            inject_drift()

                with mock.patch.object(clearance, "_signature", side_effect=drift_after_signature):
                    with self.assertRaises(ValueError):
                        replay.write()
                self.assertEqual(len(drift_states), 1)
                self.assertEqual(replay.github.calls, expected[:boundary])
                self.assertEqual(backend_state(), drift_states[0])
                self.assertFalse(replay.github.back_reads)

    def test_live_tip_may_advance_before_a_boundary_if_the_exact_receipt_still_has_clearance(self):
        replay = fixture()
        raw = replay.approve()
        moved = False

        def move_after_reserve(url):
            nonlocal moved
            if replay.github.calls and not moved:
                moved = True
                replay.security_branch({replay.prepared.scope.path: raw, REVOCATIONS: data({
                    **LIVE, "revoked_keys": [{"issuer": "other", "key_id": "old"}],
                })})

        replay.before_read = move_after_reserve
        incident = replay.write()
        self.assertTrue(moved)
        self.assertEqual(len(replay.github.calls), len(incident.assets) + 3)
        replay.readback(incident)

    def test_guard_checks_current_upload_url_and_exact_buffer_before_transport(self):
        for variant in ("same-size-bytes", "case-alias"):
            with self.subTest(variant=variant):
                replay = fixture()
                replay.approve()
                send = store.Store._send

                def corrupt_upload(writer, method, url, payload, status, **kwargs):
                    if url.startswith(store.UPLOADS):
                        if variant == "same-size-bytes":
                            payload = b"x" * len(payload)
                        else:
                            base, name = url.split("?name=")
                            url = f"{base}?name={name.upper()}"
                    return send(writer, method, url, payload, status, **kwargs)

                with mock.patch.object(store.Store, "_send", new=corrupt_upload), self.assertRaisesRegex(
                        ValueError, "current upload differs"):
                    replay.write()
                self.assertEqual([url for _, url, _ in replay.github.calls], [REFS, GITHUB + "/releases"])
                self.assertFalse(replay.github.assets[5001])

    def test_new_dispatch_needs_its_own_receipt_and_keeps_quarantined_partial_state(self):
        replay = fixture()
        previous_receipt = replay.approve()
        replay.github.failure = (3, "crash")
        with self.assertRaises(OSError):
            replay.write()
        self.assertEqual(len(replay.github.calls), 3)
        previous_release = data(replay.github.releases[5001])
        previous = replay.port.json(f"{ACTIONS}/runs/{RECOVERY.run_id}/attempts/1")
        previous.update(status="completed", conclusion="failure")
        replay.port.set(f"{ACTIONS}/runs/{RECOVERY.run_id}/attempts/1", previous)
        replay.github.failure = None
        replay.recovery_run(Coordinate(82, 1, RECOVERY.head_sha), run_number=2, previous=(previous,))
        replay.prepare()
        replay.approve(previous_receipt)
        with self.assertRaisesRegex(ValueError, "does not cover the exact incident"):
            replay.write()
        self.assertEqual(len(replay.github.calls), 3)
        replay.approve()
        incident = replay.write()
        prior = json.loads(dict(incident.assets)["prior-recovery-inventory.json"])
        self.assertEqual(prior["attempts"][0]["key"], "81-1")
        self.assertTrue(prior["attempts"][0]["release"]["draft"])
        self.assertEqual(data(replay.github.releases[5001]), previous_release)
        replay.readback(incident)
