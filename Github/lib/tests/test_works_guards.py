"""Regression cases for the shared, listener-free release entry points."""
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from unittest.mock import patch
from types import SimpleNamespace

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import package_archive
import release_build
import release_outcome
import release_publish
import release_state
import test_release_outcome as outcome
import test_release_state as resolver
import works_release
import works_staging as staging


class GuardTests(unittest.TestCase):
    def test_artifact_api_has_bounded_download_and_missing_capability_is_specific(self):
        self.assertTrue(callable(getattr(release_state.Api, "artifact_bytes", None)))
        case = self.fixture()
        transfer = case.handoff(self.control.withheld(case, matches=True).comparison)
        del case.api.artifact_bytes
        with self.assertRaisesRegex(release_state.ReleaseError, "artifact download unavailable"):
            case.resolve(handoff=transfer)
        self.assertFalse(case.sink)

    def fixture(self):
        self.control = resolver.ReleaseStateTests()
        self.control.setUp()
        self.addCleanup(self.control.doCleanups)
        return self.control.works()

    def test_expired_metadata_after_download_and_ci_wait(self):
        for during in ("download", "wait"):
            with self.subTest(during=during):
                case = self.fixture()
                initial = self.control.withheld(case, matches=True).comparison
                transfer = case.handoff(initial)
                def expire():
                    case.metadata = dict(case.metadata, expired=True)
                def download(identity):
                    if during == "download":
                        expire()
                    return case.download(identity)
                case.api.artifact_bytes = download
                if during == "wait":
                    case.api.runs = [[dict(case.ci, status="waiting")], [case.ci]]
                    case.api.ci_reads = 0
                real = release_state.require_green_ci
                with patch.object(release_state, "require_green_ci",
                                  lambda *a, **kw: real(*a, **kw, sleeper=lambda _: expire())):
                    self.control.withheld(case, handoff=transfer)

        # The diagnostic wait above remains bounded. A real Create handoff
        # must immediately refuse a replacement run, even if it later passes.
        case = self.fixture()
        transfer = case.handoff(self.control.withheld(case, matches=True).comparison)
        create = object.__new__(works_release.Create)
        create.git, create.api, create.transport = case.git, case.api, case.transport
        create.sha, create.draft, create.handoff = case.sha, None, transfer
        create._transition_thread = threading.get_ident()
        case.api.ci_reads = 0
        case.api.runs = [[dict(case.ci, id=11, status="queued")], [dict(case.ci, id=11)]]
        with (patch.object(works_release, "check_upload", return_value=object()),
              patch.object(release_state, "require_green_ci",
                           lambda *a, **kw: real(*a, **kw, sleeper=lambda _: self.fail("unexpected CI wait"))),
              self.assertRaisesRegex(release_state.ReleaseError, "CI result changed during handoff")):
            create._refresh()
        self.assertEqual(1, case.api.ci_reads)
        self.assertFalse(case.sink)

    def test_enabled_noop_and_invalid_identities_fail(self):
        for repo in ("", None, [], {}, 0, " / ", "..//repo", "owner/.", "a/b\n", release_state.WORKS_REPOSITORY):
            for publish, reason, mode in (("true", "", "create"), ("false", "no-version", "create"),
                                          ("false", "stale-draft-deleted", "complete")):
                with self.subTest(repository=repo, reason=reason):
                    needs = outcome.stale_draft() if mode == "complete" else outcome.handoff()
                    decision = release_outcome.reduce_results(repository=repo, dispatch_sha=outcome.DISPATCH_SHA,
                        sha=outcome.SELECTED_SHA, version="2.0.0", enabled="true", codeql=["csharp"],
                        nightly_hook="true", needs=needs, publish=publish, noop_reason=reason, mode=mode)
                    self.assertEqual("false", decision["publish"])
                    self.assertEqual("failed", decision["document"]["outcome"])

    def publisher_directory(self):
        # A failed preflight still owns scratch that the finalizer must retire.
        env = dict(GITHUB_REPOSITORY="Example/Module", GITHUB_SHA=outcome.DISPATCH_SHA)
        with (patch.dict(os.environ, env, clear=True), patch.object(sys, "argv", ["release_publish.py", "prepare"]),
              patch.object(release_publish, "outputs") as sink, redirect_stderr(io.StringIO())):
            self.assertEqual(1, release_publish.main())
            return Path(sink.call_args.args[0]["state"])

    def test_outcome_phase_will_not_replay_works_success(self):
        def refused(directory, repository):
            env = dict(RELEASE_STATE=str(directory), GITHUB_SHA=outcome.SELECTED_SHA,
                       GITHUB_REPOSITORY=repository, RELEASE_PREPARE_RESULT="success",
                       RELEASE_LOGIN_RESULT="success", RELEASE_PUBLISH_RESULT="success")
            with (patch.dict(os.environ, env, clear=True), patch.object(sys, "argv", ["release_publish.py", "outcome"]),
                  patch.object(release_publish, "outputs") as sink, redirect_stderr(io.StringIO())):
                self.assertEqual(1, release_publish.main())
                sink.assert_not_called()

        with tempfile.TemporaryDirectory() as root:
            unrelated = Path(root) / "unrelated"
            unrelated.mkdir()
            marker = unrelated / "state.json"
            marker.write_text("untouched")
            link = Path(root) / "alias"
            link.symlink_to(unrelated)
            for repository in (release_state.WORKS_REPOSITORY, "", "owner/."):
                with self.subTest(repository=repository):
                    directory = self.publisher_directory()
                    doc = release_outcome.outcome_document(outcome.SELECTED_SHA, "published", "2.0.0")
                    release_publish.write_state(directory, {"document": doc})
                    (directory / "payload").symlink_to(unrelated)
                    refused(directory, repository)
                    self.assertFalse(directory.exists())
                    refused(unrelated, repository)
                    refused(link, repository)
                    self.assertEqual("untouched", marker.read_text())
                    self.assertTrue(link.is_symlink())
            directory = self.publisher_directory()
            original = Path(root) / "original"
            directory.rename(original)
            directory.mkdir(mode=0o700)
            for path in original.iterdir():
                (directory / path.name).write_bytes(path.read_bytes())
            refused(directory, release_state.WORKS_REPOSITORY)
            self.assertTrue((directory / "state.json").exists())
            directory.rename(Path(root) / "replacement")

    def test_malformed_publisher_values_refuse_writes_and_report_failed_dispatch(self):
        missing = object()
        published = release_outcome.outcome_document(outcome.SELECTED_SHA, "published", "2.0.0")
        ready = dict(published, outcome="ready", draftId=1, lastTag="")
        for success in (published, ready):
            for values in (missing, None, [], "", 0, True, {}, {"repository": None}, {"repository": "Other/Module"}):
                with self.subTest(status=success["outcome"], values=values), tempfile.TemporaryDirectory() as root:
                    directory = self.publisher_directory()
                    state = {"document": success}
                    if values is not missing:
                        state["values"] = values
                    release_publish.write_state(directory, state)
                    env = dict(RELEASE_STATE=str(directory), GITHUB_SHA=outcome.DISPATCH_SHA,
                               GITHUB_REPOSITORY="Example/Module", GITHUB_TOKEN="inert",
                               RELEASE_PREPARE_RESULT="success", RELEASE_LOGIN_RESULT="success",
                               RELEASE_PUBLISH_RESULT="success", RELEASE_READY_UPLOAD_RESULT="success")
                    with (patch.dict(os.environ, env, clear=True), redirect_stderr(io.StringIO()),
                          patch.object(release_publish, "private_directory", return_value=Path(root)),
                          patch.object(release_publish, "push_packages") as push,
                          patch.object(release_publish, "outputs") as sink):
                        for phase in ("publish", "ready"):
                            with self.subTest(phase=phase), patch.object(sys, "argv", ["release_publish.py", phase]):
                                self.assertEqual(1, release_publish.main())
                                push.assert_not_called()
                                sink.assert_not_called()
                        with self.subTest(phase="outcome"), patch.object(sys, "argv", ["release_publish.py", "outcome"]):
                            self.assertEqual(0, release_publish.main())
                            self.assertEqual("failed", sink.call_args.args[0]["outcome"])
                            self.assertEqual(release_outcome.outcome_document(outcome.DISPATCH_SHA, "failed"),
                                             json.loads((Path(root) / "outcome.json").read_bytes()))
                            self.assertFalse(directory.exists())

    def test_build_refuses_independent_pack(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "payload"
            with self.assertRaisesRegex(ValueError, "Works release withheld"):
                release_build.build_release(None, output, version="2.2.2", sha=outcome.SELECTED_SHA,
                                            repository=release_state.WORKS_REPOSITORY)
            self.assertFalse(output.exists())

    def test_group_signalled_before_wait_or_pid_reuse(self):
        events = []
        wait = subprocess.Popen.wait
        kill = os.killpg
        def reap(process, *args, **kwargs):
            result = wait(process, *args, **kwargs)
            events.append("reaped")
            return result
        def terminate(group, sig):
            if "reaped" in events:
                events.append("reused")
                return
            events.append("terminate")
            kill(group, sig)
        with patch.object(subprocess.Popen, "wait", reap), patch.object(os, "killpg", terminate):
            result = package_archive.bounded_process(["/bin/true"], cwd=os.getcwd(), env={})
        self.assertEqual(0, result.returncode)
        self.assertEqual(["terminate", "reaped"], events)

    def test_bounded_timeout_and_cancellation_leave_unrelated_process_alone(self):
        with subprocess.Popen(["sleep", "20"], start_new_session=True) as unrelated:
            try:
                for cancel in (False, True):
                    with self.subTest(cancel=cancel):
                        with patch.object(package_archive.os, "killpg", wraps=os.killpg) as kill:
                            args = ["bash", "-c", "sleep 20 & wait"]
                            if cancel:
                                with patch.object(os, "set_blocking", side_effect=KeyboardInterrupt), \
                                        self.assertRaises(KeyboardInterrupt):
                                    package_archive.bounded_process(args, cwd=os.getcwd(), env={})
                            else:
                                with self.assertRaises(subprocess.TimeoutExpired):
                                    package_archive.bounded_process(args, cwd=os.getcwd(), env={}, timeout=.15)
                            self.assertEqual(1, kill.call_count)
                            self.assertEqual(signal.SIGKILL, kill.call_args.args[1])
                            self.assertNotEqual(unrelated.pid, kill.call_args.args[0])
                            self.assertIsNone(unrelated.poll())
            finally:
                unrelated.kill()

    def test_begin_cannot_overtake_a_completion_then_restore_the_old_receipt(self):
        attempts = staging.Attempts()
        first = attempts.begin()
        entered, resume = threading.Event(), threading.Event()

        class SlowReceipt:
            @property
            def attempt(self):
                entered.set()
                resume.wait(2)
                return first

        with ThreadPoolExecutor(2) as pool:
            complete = pool.submit(attempts.complete, SlowReceipt())
            self.assertTrue(entered.wait(2))
            second = pool.submit(attempts.begin)
            try:
                second.result(timeout=.1)
            except TimeoutError:
                pass
            finally:
                resume.set()
            complete.result()
            self.assertEqual(second.result(), attempts.current)
            self.assertIsNone(attempts.receipt)

    def test_concurrent_consumers_only_one_receives_bytes(self):
        attempts = staging.Attempts()
        identity = attempts.begin()
        ledger = b""
        raw = staging.encode(dict(ledger=staging.digest(ledger), attempt=identity, qualifying=False,
                                  publication="withheld", archives={}))
        attempts.complete(staging.Receipt(identity, staging.digest(raw), staging.digest(ledger)))
        evidence = staging.Evidence(raw, ledger, {})
        start = threading.Barrier(8)
        def consume(_):
            start.wait(timeout=3)
            try:
                return attempts.consume(evidence)["attempt"]
            except ValueError:
                return None
        with ThreadPoolExecutor(8) as pool:
            self.assertCountEqual([identity] + [None] * 7, list(pool.map(consume, range(8))))

    def test_external_issuance_cannot_be_packed_again_under_a_new_uuid(self):
        attempts = staging.Attempts()
        issue = dict(issued=3, run=11, attempt=2, check=31)
        first = attempts.begin()
        reader = SimpleNamespace(attempts=attempts)
        attempts.reserve(first, issue, reader)
        foreign = staging.Attempts()
        with self.assertRaisesRegex(ValueError, "issuance-stream"):
            foreign.reserve(foreign.begin(), issue, reader)
        with self.assertRaisesRegex(ValueError, "repeated-issuance"):
            attempts.reserve(attempts.begin(), dict(issue, issued=4, check=32), reader)
        with self.assertRaisesRegex(ValueError, "superseded"):
            attempts.complete(staging.Receipt(first, "old", "old"))
        attempts.reserve(attempts.begin(), dict(issue, attempt=3), reader)
        self.assertIsNone(attempts.receipt)

    def test_original_reader_and_single_consumer_required_for_sealed_artifact(self):
        attempts = staging.Attempts()
        identity = attempts.begin()
        reader, owner = SimpleNamespace(attempts=attempts), object()
        attempts.reserve(identity, dict(run=11, attempt=2), reader)
        artifact = SimpleNamespace(receipt=staging.Receipt(identity, "report", "ledger"))
        attempts.complete(artifact.receipt, artifact)
        with self.assertRaisesRegex(ValueError, "stale-evidence"):
            attempts.claim(owner, artifact, object())
        attempts.claim(owner, artifact, reader)
        with self.assertRaisesRegex(ValueError, "stale-evidence"):
            attempts.claim(object(), artifact, reader)
        attempts.begin()
        recorded = []
        with self.assertRaisesRegex(ValueError, "superseded"):
            attempts.record(owner, recorded.append, "draft")
        self.assertFalse(recorded)

    def test_new_reachable_tag_in_current_api_invalidates_the_frozen_predecessor(self):
        case = self.fixture()
        previous = case.request["predecessor"]
        case.version = {"version": "1.1.0"}
        case.draft = None
        published = dict(id=1, tag_name=previous["tag"], draft=False)
        own = dict(id=2, tag_name="v1.1.0", draft=True, author={"login": "github-actions[bot]"})
        for inline in (None, own):
            case.draft = works_release.encode(inline) if inline else None
            case.api.drafts = [published] + ([inline] if inline else [])
            works_release.Create.check_drafts(case)
            for login in ("operator", "github-actions[bot]"):
                with self.subTest(inline=bool(inline), author=login):
                    other = dict(own, id=3, author={"login": login}, body="unmarked")
                    with (patch.object(case.api, "drafts", [*case.api.drafts, other]),
                          self.assertRaises(ValueError)):
                        works_release.Create.check_drafts(case)
        case.draft = None
        case.producer = case.check_drafts = lambda: None
        tags = [dict(name=previous["tag"], commit=dict(sha=previous["target"]))]
        def pages(path, **options):
            return iter(tags if "/tags?" in path else [case.ci])
        def get(path, **options):
            if path.endswith("/git/ref/heads/main"):
                return dict(ref="refs/heads/main", object=dict(type="commit", sha=case.sha))
            if path.endswith("/tags/v1.0.0"):
                return [dict(ref="refs/tags/v1.0.0", object=dict(type="commit", sha=previous["target"]))]
            return []
        case.api.pages, case.api.get = pages, get
        works_release.Create.current(case, case.ci, case.delivery, previous)
        tags.append(dict(name="v1.0.1", commit=dict(sha=case.sha)))
        with self.assertRaises(ValueError):
            works_release.Create.current(case, case.ci, case.delivery, previous)
