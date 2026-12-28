"""Offline authenticated-transport fixtures; no live gate qualification claims."""
import base64
import importlib.util
import json
import hashlib
import sys
import time
import subprocess
import tempfile
import urllib.parse
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("candidate_policy", ROOT / "candidate_policy.py")
POLICY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(POLICY)


import candidate_authority as authority


class CandidatePolicyTests(unittest.TestCase):
    def setUp(self):
        from cryptography.hazmat.primitives.asymmetric import rsa
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.mutation = None
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        home = Path(scratch.name)
        self.entry = {"ModuleId": "orders", "ReviewerId": 1, "ReleaseActorId": 2, "PullRequests": True,
                      "ToolVersion": "7.1.2", "Suite": {"RequiredTestIds": ["Orders.Tests.Run"]}, "Artifacts": [{"Id": "Orders"}], "IsolatedProjects": ["tests/Orders.csproj"]}
        (home / "candidate-enrollment.json").write_text(json.dumps({"Hexalith/Orders": self.entry}))
        (home / "candidate-caller.yml.in").write_bytes((ROOT / "candidate-caller.yml.in").read_bytes())
        self.enterContext(patch.object(authority, "HERE", home))
        self.enterContext(patch.object(authority.subprocess, "check_output", return_value="f" * 40))
        self.env = {
            "CANDIDATE_BUILDS_WORKFLOW_SHA": "f" * 40,
            "GITHUB_JOB": "issue", "GITHUB_REPOSITORY": "Hexalith/Orders", "GITHUB_RUN_ID": "101",
            "GITHUB_RUN_ATTEMPT": "1", "GH_TOKEN": "read-only-fixture",
            "GITHUB_EVENT_NAME": "pull_request", "GITHUB_SHA": "a" * 40,
            "GITHUB_REF": "refs/pull/7/merge",
            "ACTIONS_ID_TOKEN_REQUEST_URL": "https://oidc.invalid/?request=fixture",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "fixture-oidc-request",
        }
        self.event = "pull_request"
        self.state = "open"
        self.parents = ["c" * 40, "b" * 40]
        self.events = []
        self.calls = []
        self.run_head = None
        self.dispatch_branch = "main"
        self.approved = True
        self.review_approved = True
        self.run_attempt = None
        self.merge_commit = "a" * 40
        self.omit_merge_commit = False

    @staticmethod
    def encoded(value):
        return base64.urlsafe_b64encode(value).decode().rstrip("=")

    def signed(self, url):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        audience = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["audience"][0]
        now = int(time.time())
        claims = {"iss": authority.ISSUER, "aud": audience, "run_id": self.env["GITHUB_RUN_ID"],
                  "run_attempt": self.env["GITHUB_RUN_ATTEMPT"], "repository": "Hexalith/Orders",
                  "sha": self.env["GITHUB_SHA"], "ref": self.env["GITHUB_REF"], "event_name": self.event,
                  "actor_id": "2", "runner_environment": "github-hosted", "environment": "candidate-policy",
                  "workflow_sha": self.env["GITHUB_SHA"], "job_workflow_sha": "f" * 40,
                  "workflow_ref": "Hexalith/Orders/.github/workflows/candidate.yml@" + self.env["GITHUB_REF"],
                  "job_workflow_ref": "Hexalith/Hexalith.Builds/.github/workflows/candidate-policy.yml@v7.1.2",
                  "iat": now, "nbf": now - 5, "exp": now + 300}
        if self.env["GITHUB_JOB"] == "integration":
            del claims["environment"]
            claims["job_workflow_ref"] = claims["job_workflow_ref"].replace("candidate-policy", "candidate-consumer")
        if self.mutation == "aud":
            claims["aud"] = "different"
        if self.mutation == "alias":
            claims["job_workflow_ref"] = claims["job_workflow_ref"].split("@")[0] + "@main"
        data = ".".join(self.encoded(json.dumps(value).encode()) for value in ({"alg": "RS256", "kid": "id"}, claims))
        signature = self.key.sign(data.encode(), padding.PKCS1v15(), hashes.SHA256())
        if self.mutation == "signature":
            signature = bytes(len(signature))
        return data + "." + self.encoded(signature)

    def get(self, url, token):
        self.calls.append((url, token))
        if url.startswith("https://oidc.invalid/"):
            self.assertEqual(token, "fixture-oidc-request")
            return {"value": self.signed(url)}
        if url.endswith("/jwks"):
            self.assertIsNone(token)
            public = self.key.public_key().public_numbers()
            return {"keys": [{"kid": "id", "kty": "RSA", "n": self.encoded(public.n.to_bytes(256, "big")), "e": "AQAB"}]}
        self.assertEqual(token, "read-only-fixture")
        run, attempt = self.env["GITHUB_RUN_ID"], self.env["GITHUB_RUN_ATTEMPT"]
        link = f"https://github.com/Hexalith/Orders/actions/runs/{run}/job/55"
        if "/releases/tags/" in url:
            return {"tag_name": "v7.1.2", "immutable": self.mutation != "mutable", "draft": False, "prerelease": False}
        if "/git/ref/tags/" in url:
            return {"object": {"type": "commit", "sha": "f" * 40}}
        if "/contents/" in url:
            body = (ROOT / "candidate-caller.yml.in").read_text().replace("[[ module ]]", "orders").replace(
                "[[ builds_tag ]]", "v7.1.2").replace("[[ pr_trigger ]]", authority.PR_TRIGGER)
            return {"encoding": "base64", "content": base64.b64encode((body + (" " if self.mutation == "caller" else "")).encode())}
        if "/jobs?" in url:
            return {"total_count": 1, "jobs": [{"name": "issuer / issue", "run_id": int(run), "id": 55,
                    "run_attempt": int(attempt), "html_url": link, "status": "in_progress",
                    "runner_group_name": "GitHub Actions", "labels": ["ubuntu-latest"]}]}
        if "/deployments?" in url:
            return [{"id": 77, "environment": "candidate-policy", "sha": self.env["GITHUB_SHA"]}]
        if "/statuses?" in url:
            return [{"state": "in_progress", "log_url": "foreign" if self.mutation == "deployment" else link}]
        if url.endswith("/approvals"):
            return [{"state": "approved" if self.review_approved else "rejected", "user": {"id": 3 if self.mutation == "reviewer" else 1}, "environments": [{"id": 99, "name": "candidate-policy"}],
                     "comment": "prior" if self.mutation == "prior" else f"candidate-policy {run}/{attempt}"}]
        if "/deployment-branch-policies" in url:
            return {"total_count": 2, "branch_policies": [{"type": "branch", "name": "main"},
                {"type": "branch", "name": "*" if self.mutation == "wide" else "refs/pull/*/merge"}]}
        if "/environments/" in url:
            return {"id": 99, "name": "candidate-policy", "can_admins_bypass": self.mutation == "bypass", "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True}, "protection_rules": [{"type": "required_reviewers", "reviewers": [{"type": "User", "reviewer": {"id": 1}}] if self.approved else []}]}
        if "/actions/runs/" in url:
            return {"id": int(self.env["GITHUB_RUN_ID"]), "actor": {"id": 2}, "status": "in_progress", "path": authority.CALLER, "repository": {"full_name": "Hexalith/Orders"},
                    "run_attempt": self.run_attempt or int(self.env["GITHUB_RUN_ATTEMPT"]), "event": self.event, "head_branch": self.dispatch_branch,
                    "head_sha": self.run_head or ("a" * 40 if self.event == "workflow_dispatch" else "b" * 40), "created_at": "2026-10-10T00:00:00Z", "pull_requests": [{"number": 7, "head": {"sha": "b" * 40}, "base": {"sha": "c" * 40}}]}
        if "/pulls/" in url:
            pr = {"state": self.state, "merged": False, "created_at": "2026-10-01T00:00:00Z",
                  "base": {"sha": "c" * 40, "ref": "main"}, "head": {"sha": "b" * 40}}
            if not self.omit_merge_commit:
                pr["merge_commit_sha"] = self.merge_commit
            return pr
        if "/events?" in url:
            return self.events
        if "/git/commits/" in url:
            return {"sha": "a" * 40, "parents": [{"sha": p} for p in self.parents]}
        if "/git/ref/" in url:
            return {"object": {"sha": "c" * 40}}
        self.fail(url)

    def issue(self):
        result = POLICY.issue("orders", self.env, self.get)
        raw = base64.b64decode(result["payload"])
        self.assertIn("audience=hexalith-candidate-v1%3A" + hashlib.sha256(raw).hexdigest(), self.calls[-2][0])
        self.assertEqual(result["token"].count("."), 2)
        return json.loads(raw)

    def test_signed_consumer_bootstrap_requires_the_distinct_job(self):
        with self.assertRaisesRegex(ValueError, "issuer-workflow-mismatch"):
            authority.enrollment(self.env, self.get, "consumer")
        self.env["GITHUB_JOB"] = "integration"
        entry = authority.enrollment(self.env, self.get, "consumer")
        self.assertEqual(entry["WorkflowSha"], "f" * 40)
        self.assertEqual(entry["ConsumerJobName"], "consumer / integration")
        self.assertTrue(entry["WorkflowRef"].endswith("candidate-policy.yml@v7.1.2"))
        self.mutation = "signature"
        with self.assertRaises(Exception) as failed:
            authority.enrollment(self.env, self.get, "consumer")
        self.assertEqual(type(failed.exception).__name__, "InvalidSignature")

    def test_signed_issuer_refusals(self):
        from cryptography.exceptions import InvalidSignature
        for change in ("signature", "caller", "alias", "mutable", "prior", "deployment", "bypass", "wide", "reviewer", "aud"):
            self.mutation = change
            with self.subTest(change=change), self.assertRaises((ValueError, InvalidSignature)):
                self.issue()

    def test_pr_exact_merge_and_epoch(self):
        self.events = [{"event": "reopened", "id": 9001, "created_at": "2026-10-09T00:00:00Z"}]
        value = self.issue()
        self.assertEqual(value["targetCommit"], "a" * 40)
        self.assertEqual(value["pr"]["headCommit"], "b" * 40)
        self.assertEqual(value["pr"]["baseCommit"], "c" * 40)
        self.assertEqual(value["epoch"], "9001")
        self.assertEqual(value["policyId"], POLICY.POLICY_ID)
        self.assertEqual(value["repository"], "Hexalith/Orders")
        self.assertEqual(value["moduleId"], "orders")
        self.assertEqual(value["pr"]["id"], "7")
        self.assertEqual(value["pr"]["mergeResultCommit"], value["targetCommit"])

    def test_pr_run_head_and_merge_execution_context_are_distinct(self):
        value = self.issue()
        self.assertNotEqual(value["targetCommit"], value["pr"]["headCommit"])
        self.assertNotEqual(value["pr"]["headCommit"], value["pr"]["baseCommit"])
        self.assertEqual(self.get("https://api.github.com/repos/Hexalith/Orders/actions/runs/101", "read-only-fixture")["head_sha"], value["pr"]["headCommit"])
        self.assertEqual(self.env["GITHUB_SHA"], value["targetCommit"])

    def test_wrong_github_execution_context_or_api_head_refuses(self):
        for field, replacement, message in [
            ("GITHUB_SHA", "b" * 40, "pr-binding-mismatch"),
            ("GITHUB_REF", "refs/pull/7/head", "pr-binding-mismatch"),
            ("GITHUB_EVENT_NAME", "workflow_dispatch", "github-event-binding-mismatch"),
        ]:
            with self.subTest(field=field):
                original = self.env[field]
                self.env[field] = replacement
                with self.assertRaisesRegex(ValueError, message):
                    self.issue()
                self.env[field] = original
        self.run_head = "a" * 40
        with self.assertRaisesRegex(ValueError, "pr-binding-mismatch"):
            self.issue()

    def test_retry_same_request_distinct_run_and_attempt(self):
        original = self.issue()
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        retry = self.issue()
        self.assertEqual(original["gateRunId"], retry["gateRunId"])
        self.assertNotEqual(original["runId"], retry["runId"])
        self.assertNotEqual(original["attemptId"], retry["attemptId"])
        self.assertEqual(retry["attemptSequence"], 2)

    def test_release_dispatch_independent_exact_revision(self):
        self.event = "workflow_dispatch"
        self.env["GITHUB_EVENT_NAME"] = "workflow_dispatch"
        self.env["GITHUB_REF"] = "refs/heads/main"
        first = self.issue()
        self.env["GITHUB_RUN_ID"] = "102"
        second = self.issue()
        self.assertNotEqual(first["gateRunId"], second["gateRunId"])
        self.assertEqual(first["targetCommit"], second["targetCommit"])
        self.assertNotIn("pr", second)
        self.assertEqual(second["kind"], "release")

    def test_closed_and_wrong_parent_requests_refuse_before_oidc(self):
        for state, parents, message in [("closed", self.parents, "request-not-pending"),
                                        ("open", list(reversed(self.parents)), "pr-binding-mismatch")]:
            self.state, self.parents = state, parents
            self.calls.clear()
            with self.assertRaisesRegex(ValueError, message):
                self.issue()
            self.assertFalse(any("hexalith-candidate-v1" in url for url, _ in self.calls))

    def test_unrecognized_event_refuses(self):
        self.event = "push"
        self.env["GITHUB_EVENT_NAME"] = "push"
        with self.assertRaisesRegex(ValueError, "authenticated-request-required"):
            self.issue()


    def test_release_requires_main_dispatch_ref_and_branch(self):
        self.event = self.env["GITHUB_EVENT_NAME"] = "workflow_dispatch"
        for dispatched_ref, branch in [("refs/heads/feature", "main"),
                                       ("refs/tags/v1", "main"),
                                       ("refs/heads/main", "feature")]:
            with self.subTest(dispatched_ref=dispatched_ref, branch=branch):
                self.env["GITHUB_REF"] = dispatched_ref
                self.dispatch_branch = branch
                self.calls.clear()
                with self.assertRaisesRegex(ValueError, "release-authority-mismatch"):
                    self.issue()
                self.assertFalse(any("hexalith-candidate-v1" in url for url, _ in self.calls))

    def test_missing_merge_result_refuses_before_commit_lookup(self):
        self.merge_commit = None
        for omitted in (False, True):
            with self.subTest(omitted=omitted):
                self.omit_merge_commit = omitted
                self.calls.clear()
                with self.assertRaisesRegex(ValueError, "pr-binding-mismatch"):
                    self.issue()
                self.assertFalse(any("/git/commits/" in url for url, _ in self.calls))

    def test_missing_reviewers_or_rejected_review_refuses(self):
        for approved, review in [(False, True), (True, False)]:
            with self.subTest(approved=approved, review=review):
                self.approved, self.review_approved = approved, review
                with self.assertRaisesRegex(ValueError, "approval-unavailable"):
                    self.issue()

    def test_reopen_after_request_refuses(self):
        self.events = [{"event": "reopened", "id": 9001, "created_at": "2026-10-11T00:00:00Z"}]
        with self.assertRaisesRegex(ValueError, "fresh-request-required"):
            self.issue()

    def test_attempt_mismatch_refuses(self):
        self.run_attempt = 2
        with self.assertRaisesRegex(ValueError, "latest-issued-attempt-required"):
            self.issue()

    def test_incomplete_event_pagination_refuses(self):
        self.events = [{"event": "labeled", "id": index} for index in range(100)]
        with self.assertRaisesRegex(ValueError, "authority-pagination-incomplete"):
            self.issue()
        self.assertEqual(sum("/events?" in url for url, _ in self.calls), 100)

    def test_oversized_http_response_refuses(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b"x" * (1024 * 1024 + 1)
        with patch.object(POLICY.urllib.request, "urlopen", return_value=response):
            with self.assertRaisesRegex(ValueError, "authority-response-too-large"):
                POLICY.get_json("https://fixture.invalid/oversized", "fixture")
        response.__enter__.return_value.read.assert_called_once_with(1024 * 1024 + 1)


def load_tests(loader, tests, pattern):
    # The locked stdlib test driver delegates the signature suite to the same
    # Linux distribution interpreter and cryptography library used by Actions.
    if importlib.util.find_spec("cryptography") is None:
        def system_suite():
            subprocess.run(["/usr/bin/python3", "-IB", str(Path(__file__).resolve())], check=True)
        if sys.executable != "/usr/bin/python3":
            return unittest.TestSuite([unittest.FunctionTestCase(system_suite)])
    return tests


if __name__ == "__main__":
    unittest.main()
