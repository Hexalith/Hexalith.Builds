"""Opt-in, network-isolated Works package job. Run only on the private reviewed fixture."""
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

import yaml

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "prepare"))
import prepare_linux
import release_build
import release_complete
import release_draft
import release_outcome
import release_publish
import release_state
import release_version
import works_release
import works_staging
import works_release_fixture as fixture

REPO = fixture.REPO
SOURCE = fixture.PRODUCT
VERSION = "2.3.0"
ISSUE = dict(issued=3, run=11, attempt=2, check=31)
WORKFLOW = REPO + "/.github/workflows/release.yml@refs/heads/main"


class OfflinePlugins(release_version.Plugins):
    """Use both pinned plugins from the private, lock-verified offline install."""

    def __init__(self):
        self.directory = works_staging.physical(Path(os.environ["WORKS_PLUGIN_ROOT"]))
        if not self.directory.is_relative_to(Path(os.environ["TMPDIR"])):
            raise ValueError("private plugins required")
        for name in ("package-lock.json", "package.json", "invoke_plugins.mjs"):
            if (self.directory / name).read_bytes() != (release_version.TOOLS / name).read_bytes():
                raise ValueError("plugin input drift")
        self.environment = release_version.tool_environment(self.directory)
        self.environment["NPM_CONFIG_OFFLINE"] = "true"


class Authority(fixture.Register):
    """Inert dependencies live outside the request, artifact and observed job data."""

    def __init__(self):
        super().__init__()
        self.attempts = works_staging.Attempts()
        # The historical accepted perimeter has no qualification workflow.
        # Independently model a future accepted successor with inert file bytes.
        render = fixture.sha256(b"inert qualification.yml")
        action = fixture.sha256((Path(os.environ["COORDINATOR"]) /
                                 ".github/actions/package-inputs/action.yml").read_bytes())
        tree = fixture.sha256(fixture.encoded([render, action]))[:40]
        revision = fixture.sha256(fixture.encoded([fixture.DELIVERY, tree]))[:40]
        self.proposed.update(revision=revision, tree=tree)
        self.observed = dict(previous=fixture.DELIVERY, product=SOURCE, tree=fixture.TREE, revision=revision,
                             deliveryTree=tree, rendered=render, action=action, issued=ISSUE.copy(),
                             predecessor=dict(tag="v2.2.1", target=fixture.BASE))

    def issuing(self, request):
        if request != self.request_digest:
            raise ValueError("unissued")
        return dict(**ISSUE, issuer="github-actions", ref=fixture.MAIN, workflow="qualification.yml",
                    event="workflow_dispatch", selector="package-inputs", name="custom-package-inputs",
                    request=request, target=self.target)

    def artifact_id(self, issued, receipt, checksum):
        if issued != ISSUE or hasattr(self, "sealed"):
            raise ValueError("unexpected upload")
        self.sealed = receipt, checksum
        return 41

    def accepted(self):
        return self.observed

    def dispatch(self):
        return self.release

    def permits(self, request, selection, action, dispatch):
        return ((request, selection) == self.active and dispatch == self.release and action in self.allowed)

    def generation(self):
        return fixture.sha256(fixture.encoded([super().generation(), self.release, self.observed, self.allowed]))


class RecordingTransport:
    """Exercise Api.get/pages and DraftApi's bounded redirect without opening sockets."""

    def __init__(self, artifact, ci):
        self.payload = artifact.payload
        self.ci = ci
        self.drafts, self.publications = [], []
        self.downloads = self.metadata_reads = 0
        self.metadata = dict(id=41, name="release", expired=False, digest=artifact.checksum,
                             expires_at="2026-12-25T00:00:00Z", workflow_run=dict(id=11, head_sha=SOURCE))
        self.producer = dict(id=11, run_attempt=2, path=".github/workflows/qualification.yml",
                             event="workflow_dispatch", head_sha=SOURCE, head_branch="main",
                             status="completed", conclusion="success")
        self.main, self.base, self.tags = SOURCE, fixture.BASE, []
        self.stable = [dict(name="v2.2.1", commit=dict(sha=fixture.BASE))]
        self.on_download = lambda: None

    def open(self, request, *, timeout):
        if isinstance(request, str):
            if request != "https://inert.invalid/archive":
                raise AssertionError("unexpected download")
            self.downloads += 1
            self.on_download()
            data = self.payload
        else:
            prefix = f"https://api.github.com/repos/{REPO}"
            if request.get_method() != "GET" or not request.full_url.startswith(prefix):
                raise AssertionError("unexpected request")
            path = request.full_url.removeprefix(prefix)
            if path == "/actions/artifacts/41/zip":
                raise urllib.error.HTTPError(request.full_url, 302, "", {"Location": "https://inert.invalid/archive"}, None)
            if path == "/actions/artifacts/41":
                self.metadata_reads += 1
                result = self.metadata
            elif path == "/actions/runs/11":
                result = self.producer
            elif path == f"/actions/workflows/ci.yml/runs?head_sha={SOURCE}&per_page=100":
                result = {"workflow_runs": [self.ci]}
            elif path == "/releases?per_page=100":
                result = self.drafts
            elif path == "/tags?per_page=100":
                result = self.stable
            elif path == "/git/ref/heads/main":
                result = dict(ref=fixture.MAIN, object=dict(type="commit", sha=self.main))
            elif path == "/git/matching-refs/tags/v2.2.1":
                result = [dict(ref="refs/tags/v2.2.1", object=dict(type="commit", sha=self.base))]
            elif path == "/git/matching-refs/tags/v" + VERSION:
                result = self.tags
            else:
                raise AssertionError("unexpected endpoint")
            data = fixture.encoded(result)
        response = io.BytesIO(data)
        response.headers = {"Content-Length": str(len(data))}
        response.status = 200
        return response

    def draft(self, document):
        draft = dict(document, author={"login": "github-actions[bot]"}, id=51)
        self.drafts.append(draft)
        return draft

    def publish(self, archives):
        self.publications.append(dict(archives))


class CreateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        coordinator = Path(os.environ["COORDINATOR"])
        scratch = Path(os.environ["TMPDIR"])
        if not coordinator.resolve().is_relative_to(scratch) or coordinator.is_symlink():
            raise ValueError("private fixture required")
        inputs = coordinator / "scripts/tests/works-package-inputs.json"
        verifier = coordinator / "scripts/verify-package-inputs.py"
        original, script = inputs.read_bytes(), verifier.read_bytes()
        manifest = json.loads(original)
        before = fixture.sha256(fixture.encoded(manifest))
        if (before != "9d59efd2326b825ddbcac294233e2e1b9e411576fe52de3cf86eaff167d388f5"
                or fixture.sha256(script) != "f9ac8dcd5bbe73efa49f9d07cbb78d44250d526fff9a05a66f67218d1007417b"):
            raise ValueError("frozen fixture drift")
        # A separate pending create request at the computed version. Keep the
        # product, packer, action, audits and every verifier assertion unchanged.
        cls.request = manifest["request"]
        cls.request["action"] = "create"
        manifest["fixtureVersion"] = cls.request["version"] = VERSION
        cls.authority = reader = Authority()
        reader.plugins = OfflinePlugins()
        cls.request["target"]["proposal"] = reader.proposal()
        reader.target = deepcopy(cls.request["target"])
        updated = fixture.encoded(manifest)
        reader.request_digest = fixture.sha256(fixture.encoded(cls.request))
        reader.inputs_digest = fixture.sha256(updated)
        rebound = script.replace(before.encode(), reader.inputs_digest.encode())
        reader.verifier_digest = fixture.sha256(rebound)
        cls.attempts = reader.attempts
        if reader.rows or reader.signed or reader.receipt or hasattr(reader, "report_bytes"):
            raise AssertionError("pre-approved evidence")
        try:
            inputs.write_bytes(updated)
            verifier.write_bytes(rebound)
            arguments = dict(coordinator=coordinator, inputs=updated, repos=Path(os.environ["STAGING_INPUTS"]),
                             scratch=scratch, cache=Path.home(), reader=reader, parse_action=yaml.safe_load)
            if works_staging.PRODUCT_ENV.intersection(os.environ):
                raise AssertionError("prefilled exports")
            with patch.object(reader, "plugins", side_effect=["patch", "inert notes"]):
                with unittest.TestCase().assertRaisesRegex(ValueError, "Works comparison refused"):
                    prepare_linux.prepare_works_package_inputs(**arguments, attempts=cls.attempts)
            cls.artifact = prepare_linux.prepare_works_package_inputs(**arguments, attempts=cls.attempts)
            with patch.object(works_staging, "execute", side_effect=AssertionError("second pack")):
                with unittest.TestCase().assertRaisesRegex(ValueError, "issuance-stream"):
                    prepare_linux.prepare_works_package_inputs(**arguments, attempts=works_staging.Attempts())
            if reader.sealed != (cls.artifact.receipt, cls.artifact.checksum):
                raise AssertionError("unbound artifact")
        finally:
            inputs.write_bytes(original)
            verifier.write_bytes(script)
        if list(scratch.glob("works-????????")) or works_staging.PRODUCT_ENV.intersection(os.environ):
            raise AssertionError("stage remains")
        cls.verifier = reader.verifier_digest

    def setUp(self):
        artifact = self.artifact
        self.report = works_staging.receive(artifact.receipt, artifact.evidence)
        self.assertEqual((fixture.TESTS, fixture.PACKAGES, 10, 5),
                         (self.report["tests"], self.report["consumers"], len(self.report["archives"]),
                          len(self.report["consumerProofs"])))
        self.assertEqual((SOURCE, fixture.TREE, VERSION),
                         (self.report["product"], self.report["tree"], self.report["version"]))
        self.original = dict(artifact.evidence.archives)
        self.history = {}
        self.record("collected", self.original)

    def start(self, *, original=False, event="push", change=lambda case: None, approvals=lambda reader: None):
        # Negative cases are independent snapshots at the unclaimed boundary.
        # Only the positive control consumes the live staging register.
        reader = self.authority if original else Authority()
        attempts = reader.attempts
        if not original:
            with patch("uuid.uuid4", return_value=self.artifact.receipt.attempt):
                attempts.reserve(attempts.begin(), ISSUE, reader)
            attempts.complete(self.artifact.receipt, self.artifact)
        case = fixture.Fixture.frozen(type("Control", (), {})())
        case.selection["version"] = VERSION
        case.attempt["target"]["proposal"] = reader.proposal()
        self.reader = reader
        reader.release = dict(repository=REPO, ref=fixture.MAIN, workflow="release.yml", event="workflow_dispatch",
                              sha=SOURCE, run=20, attempt=1, mode="create", environment="hexalith-release")
        reader.allowed = ["create", "publish"]
        reader.report_bytes = self.artifact.evidence.report
        reader.rows = [case.attempt]
        reader.receipt = dict(id=41, digest=self.artifact.checksum, run=11, attempt=2, issued=3, check=31,
                              stage=self.artifact.receipt.attempt, report=self.artifact.receipt.report,
                              inputs=self.report["inputs"], ledger=self.artifact.receipt.ledger,
                              releaseRun=20, releaseAttempt=1)
        case.request = deepcopy(self.request)
        case.attempt["request"] = case.selection["request"] = self.report["request"]
        case.selection["binding"] = reader.receipt.copy()
        case.selection["ci"]["event"] = case.ci["event"] = event
        case.selection["archives"] = self.report["archives"].copy()
        case.selection["proof"]["report"] = case.check["report"] = self.artifact.receipt.report
        self.wire = RecordingTransport(self.artifact, case.ci)
        self.enterContext(patch.object(urllib.request, "build_opener", return_value=self.wire))
        self.api = release_state.Api(REPO, "inert")
        self.git = case.git
        change(case)
        reader.reserve(case.request, case.selection)
        reader.signed = [reader.sign(role, dict(json.loads(body), allowedActions=["create"]))
                         for role, body, _ in reader.signed]
        approvals(reader)
        self.flow = works_release.Create(attempts=attempts, artifact=self.artifact, git=self.git, api=self.api,
            transport=case.transport, reader=reader, request=case.request, selection=case.selection,
            run=20, recorder=self.wire)
        return self.flow

    def record(self, name, archives=None):
        if archives is None:
            archives = {key.removeprefix("packages/"): data for key, data in self.flow.files.items()}
        self.assertEqual(self.original, archives)
        self.history[name] = {key: fixture.sha256(body) for key, body in sorted(archives.items())}
        self.assertEqual(self.report["archives"], self.history[name])

    def build(self):
        self.flow.refresh()
        self.transferred = release_build.build_release(None, None, version=VERSION, sha=SOURCE,
                                                       repository=REPO, works=self.flow)
        self.record("build")

    def draft(self):
        self.outputs = release_draft.create_draft(self.git, self.api, sha=SOURCE, version=VERSION, artifact_id=41,
            digest=self.artifact.checksum, run_id=20, run_attempt="1", notes=self.flow.version["notes"], works=self.flow)
        self.record("draft")
        self.assertEqual(("11", "2", "20", "1"), tuple(self.outputs[key] for key in
            ("artifact-run", "artifact-attempt", "release-run", "release-attempt")))

    def reduce(self, change=lambda needs: None):
        needs = {name: {"result": "success"} for name in ("codeql", "nightly-hook")}
        for key, data in (("resolve", {"mode": "create", "enabled": "true", "sha": SOURCE}),
                          ("version", self.flow.version), ("build", self.transferred), ("draft", self.outputs)):
            needs[key] = dict(result="success", outputs=data.copy())
        change(needs)
        return release_outcome.reduce_results(repository=REPO, dispatch_sha=SOURCE, sha=SOURCE,
            enabled="true", version=VERSION, codeql=json.loads(self.flow.settings["codeql"]),
            nightly_hook=self.flow.settings["nightly-hook"], needs=needs, works=self.flow)

    def authenticate(self):
        self.assertEqual(dict(error="", publish="false", upload="false", document=None), self.reduce())
        self.record("outcome")
        self.values = release_publish.authenticate(self.git, self.api, self.outputs, None, WORKFLOW, works=self.flow)
        self.record("authenticated")

    def publish(self):
        release_publish.push_packages(None, self.values, "", works=self.flow)

    def test_one_artifact_through_recording_publisher(self):
        flow = self.start(original=True)
        self.build()
        self.draft()
        self.authenticate()
        self.publish()
        self.assertEqual(1, len(self.wire.publications))
        self.record("publisher", self.wire.publications[0])
        self.assertEqual(5, self.wire.downloads)
        self.assertGreaterEqual(self.wire.metadata_reads, 10)
        with self.assertRaises(ValueError):
            self.publish()
        with self.assertRaises(ValueError):
            self.draft()
        with self.assertRaises(ValueError):
            self.attempts.consume(self.artifact.evidence)
        self.assertEqual((1, 1), (len(self.wire.drafts), len(self.wire.publications)))
        record = dict(qualifying=False, publication="withheld", hashes=self.history,
                      binding=flow.binding(), request=flow.initial.request, selection=flow.initial.selection,
                      version=VERSION, predecessor=flow.request["predecessor"], verifier=self.verifier,
                      simulatedAcceptance=self.reader.accepted(), notes=fixture.sha256(flow.version["notes"].encode()),
                      downloads=self.wire.downloads, metadataReads=self.wire.metadata_reads)
        root = Path(os.environ["STAGING_RESULTS"])
        (root / "comparison.json").write_bytes(fixture.encoded(record))
        (root / "report.json").write_bytes(self.artifact.evidence.report)
        (root / "release-artifacts.sha256").write_bytes(self.artifact.evidence.ledger)

    def test_ineligible_producer_dispatch_or_approval_never_reaches_draft(self):
        for fault in ("duplicate", "skipped", "issuer", "job", "pr", "nightly", "retry", "no-create",
                      "comparison", "digest", "workflow", "permission", "missing", "producer", "dispatch",
                      "delivery", "predecessor", "ci", "foreign", "diagnostic", "attempt", "action"):
            with self.subTest(fault=fault):
                def change(case):
                    if fault == "duplicate":
                        case.attempt["checks"].append(case.check.copy())
                    elif fault == "skipped":
                        case.check["conclusion"] = "skipped"
                    elif fault == "issuer":
                        case.attempt["issuer"] = "caller"
                    elif fault == "job":
                        case.check["name"] = "ci"
                    elif fault == "nightly":
                        self.reader.release["event"] = "schedule"
                    elif fault == "retry":
                        self.reader.release["attempt"] = 2
                    elif fault == "no-create":
                        self.reader.allowed.remove("create")
                    elif fault == "comparison":
                        case.request["action"] = "compare-create"
                    elif fault == "digest":
                        self.reader.receipt["digest"] = "sha256:" + "0" * 64
                    elif fault == "workflow":
                        self.reader.observed["rendered"] = "0" * 64
                    elif fault == "action":
                        self.reader.observed["action"] = "0" * 64
                    elif fault == "producer":
                        self.wire.producer["run_attempt"] = 3
                    elif fault == "attempt":
                        case.selection["binding"]["attempt"] = 2.0
                    elif fault == "dispatch":
                        self.reader.release["ref"] = "refs/heads/Main"
                    elif fault == "delivery":
                        self.reader.observed["revision"] = fixture.DELIVERY
                    elif fault == "predecessor":
                        case.selection["predecessor"]["target"] = "d" * 40
                    elif fault == "ci":
                        self.wire.ci["head_branch"] = "topic"
                    elif fault == "foreign":
                        case.selection["trusted"] = True
                    elif fault == "diagnostic":
                        self.reader.report_bytes = fixture.encoded({"qualifying": False, "publication": "withheld"})
                def approvals(reader):
                    if fault == "permission":
                        role, body, _ = reader.signed[0]
                        reader.signed[0] = reader.sign(role, dict(json.loads(body), allowedActions=["compare-create"]))
                    elif fault == "missing":
                        reader.signed.pop()
                self.start(event="pull_request" if fault == "pr" else "push", change=change, approvals=approvals)
                self.assertEqual(self.flow.generation, self.reader.generation())
                with (patch.object(works_release, "decisions", wraps=works_release.decisions) as decisions,
                      self.assertRaises(ValueError)):
                    self.build()
                if fault in ("permission", "missing"):
                    decisions.assert_called_once()
                self.assertEqual("refused", self.flow.phase)
                self.assertFalse(self.wire.drafts or self.wire.publications)

    def test_actual_nightly_shape_cannot_retry_as_an_ordinary_dispatch(self):
        flow = self.start()
        with self.assertRaises(ValueError):
            release_state.resolve(self.git, self.api, sha=SOURCE, ref=fixture.MAIN, switch="true",
                                  delivered_sha=fixture.DELIVERY, works_review=flow, transport=flow.transport)
        with self.assertRaises(ValueError):
            self.build()
        self.assertFalse(self.wire.drafts or self.wire.publications)

    def test_failed_external_handoff_cannot_resume_after_evidence_recovers(self):
        for entry in ("resolve", "refresh"):
            with self.subTest(entry=entry):
                flow = self.start()
                self.build()
                with patch.dict(self.wire.metadata, expired=True), self.assertRaises(ValueError):
                    if entry == "refresh":
                        flow.refresh()
                    else:
                        release_state.resolve(self.git, self.api, sha=SOURCE, ref=fixture.MAIN, switch="true",
                            works_review=flow, transport=flow.transport, handoff=flow.handoff)
                with self.assertRaises(ValueError):
                    self.draft()
                self.assertFalse(self.wire.drafts or self.wire.publications)

    def test_failed_identity_cannot_retry_with_original_bindings(self):
        for stage in ("build", "draft", "authenticate", "publish"):
            with self.subTest(stage=stage):
                flow = self.start()
                if stage == "build":
                    flow.refresh()
                    with self.assertRaises(ValueError):
                        release_build.build_release(None, None, version=VERSION, sha=SOURCE,
                                                    repository="Example/Module", works=flow)
                    with self.assertRaises(ValueError):
                        release_build.build_release(None, None, version=VERSION, sha=SOURCE, repository=REPO, works=flow)
                else:
                    self.build()
                    if stage == "draft":
                        with patch.object(self, "git", object()), self.assertRaises(ValueError):
                            self.draft()
                        with self.assertRaises(ValueError):
                            self.draft()
                        self.assertFalse(self.wire.drafts)
                    else:
                        self.draft()
                        if stage == "authenticate":
                            self.assertFalse(self.reduce()["error"])
                            for api in (object(), self.api):
                                with self.assertRaises(ValueError):
                                    release_publish.authenticate(self.git, api, self.outputs, None, WORKFLOW, works=flow)
                        else:
                            self.authenticate()
                            with patch.object(self.api, "repository", "Example/Module"), self.assertRaises(ValueError):
                                self.publish()
                            with self.assertRaises(ValueError):
                                self.publish()
                self.assertEqual("refused", flow.phase)
                self.assertFalse(self.wire.publications)

    def test_supersession_at_draft_and_ambiguous_workflow_refuse(self):
        for fault in ("owner", "tag", "caller"):
            with self.subTest(fault=fault):
                flow = self.start()
                self.build()
                if fault == "caller":
                    self.draft()
                    self.assertFalse(self.reduce()["error"])
                    with self.assertRaises(ValueError):
                        release_publish.authenticate(self.git, self.api, self.outputs, None,
                            WORKFLOW.replace("@", "@refs/heads/topic@"), works=flow)
                else:
                    refresh = flow._refresh
                    def change():
                        refresh()
                        flow.attempts.begin()
                    if fault == "owner":
                        flow._refresh = change
                    else:
                        self.wire.on_download = lambda: self.wire.tags.append(dict(ref="refs/tags/v" + VERSION))
                    with self.assertRaises(ValueError):
                        self.draft()
                    self.assertFalse(self.wire.drafts)
                self.assertFalse(self.wire.publications)

    def test_both_draft_targets_even_on_direct_and_nightly_calls(self):
        for sha in (fixture.BASE, SOURCE):
            self.start()
            self.build()
            self.wire.draft(dict(target_commitish=sha, draft=True, prerelease=False, tag_name="v" + VERSION,
                                 body="hexalith-release: " + sha))
            with self.assertRaises(ValueError):
                self.draft()
            with self.assertRaisesRegex(ValueError, "Works release withheld"):
                release_complete.complete_draft(self.git, self.api, sha=sha, version=VERSION,
                    draft_id="51", last_tag="v2.2.1", workflow_ref=WORKFLOW)
            self.assertEqual(1, len(self.wire.drafts))
            self.assertFalse(self.wire.publications)

    def test_publication_requires_separate_permission_and_unchanged_outcome(self):
        for fault in ("permission", "release-run", "artifact-attempt", "artifact-run", "artifact-digest",
                      "draft-id", "draft", "result", "replay"):
            with self.subTest(fault=fault):
                def approvals(reader):
                    if fault == "permission":
                        reader.allowed.remove("publish")
                self.start(event="workflow_dispatch", approvals=approvals)
                self.build()
                self.draft()
                def change(needs):
                    if fault == "result":
                        needs["build"]["result"] = "skipped"
                    elif fault == "draft":
                        self.wire.drafts[0]["body"] += "changed"
                    elif fault not in ("permission", "replay"):
                        needs["draft"]["outputs"][fault] = "99"
                if fault == "replay":
                    self.assertFalse(self.reduce()["error"])
                refused = self.reduce(change)
                self.assertEqual(("failed", "false"), (refused["document"]["outcome"], refused["publish"]))
                self.assertTrue(self.reduce()["error"])
                with self.assertRaises(ValueError):
                    release_publish.authenticate(self.git, self.api, self.outputs, None, WORKFLOW, works=self.flow)
                self.assertFalse(self.wire.publications)

    def test_recheck_all_ten_original_bytes_and_metadata_at_last_handoff(self):
        for fault in ("snupkg", "nupkg", "zip", "ledger", "report", "expired", "deleted", "producer",
                      "withdrawn", "pending", "failed", "cancelled", "superseded", "revoke", "expiry",
                      "release", "changed-draft", "no-download", "tag", "main", "prior",
                      "last-producer", "last-draft", "last-ci", "new-stable"):
            with self.subTest(fault=fault):
                self.start(event="workflow_dispatch")
                self.build()
                self.draft()
                self.authenticate()
                if fault in ("snupkg", "nupkg", "ledger", "report"):
                    import zipfile
                    with zipfile.ZipFile(io.BytesIO(self.wire.payload)) as archive:
                        files = {path: archive.read(path) for path in archive.namelist()}
                    key = {"ledger": "release-artifacts.sha256", "report": "report.json"}.get(
                        fault, f"packages/Hexalith.Works.Server.{VERSION}.{fault}")
                    # The DLL/PDB bytes and version remain identical.
                    files[key] += b" "
                    self.wire.payload = fixture.archive(files)
                if fault == "zip":
                    self.wire.payload += b" "
                if fault == "no-download":
                    self.api.artifact_bytes = None
                if fault == "release":
                    self.values["release-run"] = "21"
                if fault.startswith("last-") or fault == "revoke":
                    authenticate = self.reader.authenticate
                    def last_owner(*args):
                        role, body = authenticate(*args)
                        if role == "CiCd":
                            if fault == "last-producer":
                                self.wire.producer["run_attempt"] += 1
                            elif fault == "last-draft":
                                self.wire.drafts[0]["body"] += "changed"
                            elif fault == "last-ci":
                                self.wire.ci["status"] = "waiting"
                            else:
                                self.reader.revoked.add(self.reader.current["Works"])
                        return role, body
                    self.reader.authenticate = last_owner

                def during():
                    if fault == "expired":
                        self.wire.metadata["expired"] = True
                    elif fault == "tag":
                        self.wire.tags.append(dict(ref="refs/tags/v" + VERSION, object=dict(type="commit", sha=SOURCE)))
                    elif fault == "main":
                        self.wire.main = fixture.BASE
                    elif fault == "new-stable":
                        self.wire.stable.append(dict(name="v2.2.2", commit=dict(sha=SOURCE)))
                    elif fault == "prior":
                        self.wire.base = SOURCE
                    elif fault == "deleted":
                        self.wire.metadata = None
                    elif fault == "producer":
                        self.wire.producer["run_attempt"] = 3
                    elif fault == "expiry":
                        self.reader.instant = fixture.datetime.fromisoformat("2026-12-24T11:00:00Z")
                    elif fault == "changed-draft":
                        self.wire.drafts[0]["body"] += "changed"
                    elif fault == "superseded":
                        self.flow.attempts.begin()
                    elif fault in ("pending", "failed", "cancelled", "withdrawn"):
                        self.reader.rows.append(dict(issued=4, run=11, attempt=3, status=fault))
                self.wire.on_download = during
                with self.assertRaises(ValueError):
                    self.publish()
                if fault == "revoke":
                    self.assertTrue(self.reader.revoked)
                self.assertFalse(self.wire.publications)
