"""Execute the fixed publisher composite against offline platform doubles."""

from __future__ import annotations

from email import policy as email_policy
from email.parser import BytesParser
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

if __name__ == "__main__":
    # Composite shell steps use -I; the test launcher supplies fixtures only.
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_protected_publisher import (
    BUILDS, CANDIDATE, CONTENT, GITHUB, GOLDEN, NOW, PUSH, ROOT, UPLOAD,
    Objects, ProductTransport, Scenario, canonical,
)

import cryptographic_attestation
import handoff
import manifest
import protected_action as action
import protected_publisher as fixed
import publication


ACTION = ROOT.parent / "publish-domain-release"
LOGIN = "NuGet/login@8d196754b4036150537f80ac539e15c2f1028841"
UPLOAD_ARTIFACT = "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9"
KEY = "offline-only"
TOKEN = "offline-github-token"
REPOSITORY_ID = 101
META = f"{GITHUB}/actions/artifacts/88"
STORAGE = "https://results.actions.githubusercontent.com/signed-artifact-zip"


def _append(path, event):
    with path.open("a", encoding="utf-8") as log:
        log.write(json.dumps(event) + "\n")


def _streamed_marker_zip(marker, mode):
    # The pinned action streams a deflated ZIP with a data descriptor. Match
    # that ZIP shape without substituting a fake implementation of readback.
    class Unseekable(io.BytesIO):
        def seek(self, offset, whence=0):
            raise io.UnsupportedOperation("not seekable")

    stream = Unseekable()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("not-the-marker.json" if mode == "wrong-member" else fixed.MARKER_NAME, marker)
        if mode == "extra-member":
            archive.writestr("extra.json", b"{}")
    return stream.getvalue()


class OfflineTransport:
    def __init__(self, work, mode, trace, limit):
        self.work = work
        self.mode = mode
        self.trace = trace
        self.limit = limit
        self.product = ProductTransport(trace, collision=mode if mode in {"tag", "release", "draft", "nuget"} else None)
        self.delayed = True

    def request(self, method, url, headers, body):
        assert KEY not in url
        assert KEY.encode() not in (body or b"")
        if url == PUSH:
            assert method == "PUT"
            assert headers["X-NuGet-ApiKey"] == KEY
            assert headers["X-NuGet-Protocol-Version"] == "4.1.0"
            assert "authorization" not in headers
            # Decode independently of the publisher implementation. Only its
            # unchanged package may be in the first part of the hosted PUT.
            value = headers["content-type"]
            message = BytesParser(policy=email_policy.default).parsebytes(
                f"Content-Type: {value}\r\nMIME-Version: 1.0\r\n\r\n".encode() + body
            )
            assert message.is_multipart() and message.get_content_type() == "multipart/form-data"
            part, = message.iter_parts()
            body = part.get_payload(decode=True)
            assert body == (self.work / "expected-package").read_bytes()
            if self.mode == "conflict":
                self.trace.append("refuse NuGet conflict")
                _append(self.work / "writes", [method, url])
                return publication.Response(409, {}, b"")
        else:
            assert all(KEY not in value for value in headers.values())
            assert "X-NuGet-Protocol-Version" not in headers
            assert headers.get("authorization") == ("Bearer " + TOKEN if url.startswith((GITHUB, UPLOAD)) else None)

        if url == f"{GITHUB}/actions/runs/40/artifacts?per_page=100":
            assert method == "GET"
            self.trace.append("refresh run artifacts")
            artifacts = [{"name": "publication-candidate-40-1"}]
            if self.mode == "replay-stale-listing":
                artifacts.append({"name": "publication-started-40-1"})
            return publication.Response(200, {}, canonical.canonical_bytes({"total_count": len(artifacts), "artifacts": artifacts}))
        if url == META:
            assert method == "GET"
            self.trace.append("authenticate marker metadata")
            if self.mode == "missing-metadata":
                return publication.Response(404, {}, b"")
            return publication.Response(200, {}, (self.work / "marker-metadata").read_bytes())
        if url == META + "/zip":
            assert method == "GET"
            self.trace.append("request exact marker archive")
            assert self.limit == handoff.MARKER_ARCHIVE_LIMIT
            location = "https://untrusted.invalid/credential-trap" if self.mode == "untrusted-redirect" else STORAGE
            return publication.Response(302, {"location": location}, b"")
        if url == STORAGE:
            assert (method, headers, body) == ("GET", {}, None)
            self.trace.append("read marker storage without credentials")
            if self.mode == "second-redirect":
                return publication.Response(302, {"location": STORAGE}, b"")
            return publication.Response(200, {}, (self.work / "uploaded-marker.zip").read_bytes())
        if method in {"POST", "PUT", "PATCH"}:
            if method == "POST" and url.startswith(UPLOAD):
                name = url.split("=", 1)[1]
                (self.work / "product" / name).write_bytes(body)
                if self.mode == "write-failure":
                    _append(self.work / "writes", [method, url])
                    self.trace.append("fail GitHub asset write")
                    return publication.Response(500, {}, b"")
            _append(self.work / "writes", [method, url])
        if (self.mode == "indexing-delay" and self.product.original is not None and
            url == f"{CONTENT}/demo/1.2.3/demo.1.2.3.nupkg" and self.delayed):
            self.trace.append("NuGet indexing 404")
            self.delayed = False
            return publication.Response(404, {}, b"")
        return self.product.request(method, url, headers, body)


def _offline_process(action_script, role):
    """Run the real entry point in a child with explicit offline service ports."""

    assert Path(action_script).resolve() == Path(action.__file__).resolve()
    work = Path(os.environ["OFFLINE_WORK"])
    mode = os.environ["OFFLINE_CASE"]
    trace = []
    scenario = Scenario()

    class LocalObjects(Objects):
        def blob(self, repository, commit, path, limit):
            if (repository, commit, path) == (
                scenario.policy_projection["repository"], scenario.policy_projection["commit"], scenario.policy_projection["path"],
            ):
                return scenario.candidate_inputs["policy_raw"]
            return super().blob(repository, commit, path, limit)

    def verify_attestation(raw, descriptor, *_args, **_kwargs):
        trace.append("verify exact attestation")
        assert raw == scenario.bundle and descriptor["candidate"] == CANDIDATE
        if mode == "attestation-denied":
            raise canonical.ContractError("offline attestation denial")

    def verify_manifest(document, candidate):
        trace.append("verify sealed v4")
        return original_verify(document, candidate)

    def classify(value):
        trace.append("authorize")
        return original_classify(value)

    original_classify = publication.classify
    original_verify = manifest.verify_manifest
    try:
        # The key is available only in the writer process, never in the
        # preparation, collision, or terminal processes.
        assert ("FIXED_NUGET_KEY" in os.environ) == (role == "publish")
        with (
            mock.patch.object(action, "_reader", return_value=LocalObjects(trace)),
            mock.patch.object(action, "_definition_fingerprints", return_value=scenario.fingerprints),
            mock.patch.object(action, "_now", return_value=NOW),
            mock.patch.object(cryptographic_attestation, "verify_frontcomposer_attestation", side_effect=verify_attestation),
            mock.patch.object(manifest, "verify_manifest", side_effect=verify_manifest),
            mock.patch.object(publication, "classify", side_effect=classify),
            mock.patch.object(publication, "UrllibTransport",
                              side_effect=lambda limit=None: OfflineTransport(work, mode, trace, limit)),
            mock.patch.object(publication.socket, "getaddrinfo", side_effect=lambda *a, **k: [
                (None, None, None, None, ("8.8.8.8", 443)),
            ]),
            mock.patch.object(publication.time, "sleep", side_effect=lambda _: trace.append("wait for NuGet indexing")),
        ):
            return action.main(role)
    finally:
        for event in trace:
            _append(work / "trace", event)


class HostedProtectedPublisherTests(unittest.TestCase):
    def invoke(self, mode="valid"):
        # Shared runner interprets the actual action mappings and executes
        # each real shell step. The only fake Actions are the two fixed pins.
        sys.path.insert(0, str(ROOT.parent / "lib" / "tests"))
        self.addCleanup(sys.path.remove, str(ROOT.parent / "lib" / "tests"))
        from actions_expressions import run_composite

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runner = work / "runner"
        runner.mkdir()
        (work / "product").mkdir()
        scenario = Scenario()
        archive = scenario.archive + b"bad" if mode == "invalid-candidate" else scenario.archive
        ci = scenario.ci_raw + b" " if mode == "invalid-ci" else scenario.ci_raw
        if mode == "nuget-user-denied":
            scenario.approvals["workflow_nuget_user"] = "unapproved-user"
        if mode == "replay":
            scenario.environment["GITHUB_RUN_ATTEMPT"] = "2"
        coordinate = {k: v for k, v in scenario.candidate_inputs.items() if k not in {"archive", "ci_raw", "policy_raw"}}
        input_bytes = {
            "archive": archive,
            "ci-handoff": ci,
            "candidate-coordinates": canonical.canonical_bytes(coordinate),
            "approval-evidence": canonical.canonical_bytes(scenario.approvals),
            "release-artifacts": canonical.canonical_bytes({"release_run": scenario.run.coordinate(), "artifacts": scenario.artifacts}),
            "attestation-bundle": scenario.bundle,
        }
        inputs = {}
        for name, value in input_bytes.items():
            path = work / name
            path.write_bytes(value)
            inputs[name] = str(path)
        exact_package = scenario.members["packages/Demo.1.2.3.nupkg"]
        (work / "expected-package").write_bytes(exact_package)
        inputs.update({"object-store": str(work), "builds-execution-sha": BUILDS,
                       "publication-gate": "TRUE" if mode == "gate-denied" else "true"})

        # A fake python3 launcher inserts only the test service adapters after
        # checking that the manifest really calls the pinned entry point.
        shim = work / "python3"
        shim.write_text(
            "#!/bin/bash\n"
            'test "$1" = "-IB" && test "$#" -eq 3 || exit 91\n'
            f'exec {shlex.quote(sys.executable)} -IB {shlex.quote(__file__)} "$2" "$3"\n',
            encoding="utf-8",
        )
        shim.chmod(0o700)
        env = {
            **scenario.environment,
            "GITHUB_WORKSPACE": str(work),
            "GITHUB_OUTPUT": str(work / "outputs"),
            "GITHUB_TOKEN": TOKEN,
            "GITHUB_REPOSITORY_ID": str(REPOSITORY_ID),
            "RUNNER_TEMP": str(runner),
            "PATH": os.pathsep.join((str(work), os.environ["PATH"])),
            "OFFLINE_WORK": str(work),
            "OFFLINE_CASE": mode,
        }
        collected = {}

        def external(pin, values):
            def fail():
                raise subprocess.CalledProcessError(1, ["offline action"])

            if pin == LOGIN:
                _append(work / "trace", "exchange")
                self.assertEqual({"user": scenario.policy["nuget_user"]}, values)
                if mode == "login-failed":
                    fail()
                if mode == "staged-asset-mutated":
                    staged, = runner.glob("hexalith-publisher-*/assets/Demo.1.2.3.nupkg")
                    staged.write_bytes(b"tampered")
                if mode == "inputs-mutated":
                    for name in ("archive", "ci-handoff", "attestation-bundle"):
                        Path(inputs[name]).write_bytes(b"changed after verified prepare")
                return {} if mode == "login-empty" else {"NUGET_API_KEY": KEY}

            self.assertEqual(UPLOAD_ARTIFACT, pin)
            self.assertEqual("error", values["if-no-files-found"])
            self.assertEqual("false", values.get("overwrite", "false"))
            path = Path(values["path"])
            if values["name"].startswith("release-publisher-evidence-"):
                _append(work / "trace", "upload terminal evidence")
                attempt = scenario.environment["GITHUB_RUN_ATTEMPT"]
                self.assertEqual(f"release-publisher-evidence-40-{attempt}", values["name"])
                collected.update({file.name: file.read_bytes() for file in path.iterdir()})
                return {"artifact-id": "202", "artifact-digest": "f" * 64}

            self.assertEqual("publication-started-40-1", values["name"])
            self.assertEqual(fixed.MARKER_NAME, path.name)
            _append(work / "trace", "create-only marker upload")
            if mode == "upload-failed":
                fail()
            marker = path.read_bytes()
            if mode in {"wrong-marker", "wrong-attempt", "wrong-candidate"}:
                changed = json.loads(marker)
                if mode == "wrong-attempt":
                    changed["release_run"]["run_attempt"] += 1
                elif mode == "wrong-candidate":
                    changed["candidate"] = "b" * 40
                else:
                    changed["started_at"] = "2026-12-06T12:00:01Z"
                marker = canonical.canonical_bytes(changed)
            raw = _streamed_marker_zip(marker, mode)
            digest = canonical.sha256_bytes(raw)
            (work / "uploaded-marker.zip").write_bytes(raw if mode != "archive-digest" else raw + b"changed")
            observation = {
                "id": 89 if mode == "metadata-id" else 88,
                "name": values["name"] + ("-wrong" if mode == "metadata-name" else ""),
                "expired": mode == "metadata-expired",
                "digest": "sha256:" + ("e" * 64 if mode == "metadata-digest" else digest),
                "workflow_run": {
                    "id": 41 if mode == "metadata-run" else 40,
                    "head_branch": "main",
                    "head_sha": "b" * 40 if mode == "metadata-candidate" else CANDIDATE,
                    "repository_id": 102 if mode == "metadata-repository" else REPOSITORY_ID,
                    "head_repository_id": REPOSITORY_ID,
                },
            }
            (work / "marker-metadata").write_bytes(canonical.canonical_bytes(observation))
            if mode == "probe-state-mutated":
                probed, = runner.glob("hexalith-publisher-*/probed.json")
                probed.write_bytes(probed.read_bytes() + b" ")
            if mode == "post-marker-asset-mutated":
                staged, = runner.glob("hexalith-publisher-*/assets/Demo.1.2.3.nupkg")
                staged.write_bytes(b"tampered after marker preparation")
            receipt = {"artifact-id": "88", "artifact-digest": digest}
            if mode == "no-upload-id":
                receipt.pop("artifact-id")
            if mode == "no-upload-digest":
                receipt.pop("artifact-digest")
            return receipt

        outputs, processes = run_composite(ACTION, inputs, env, cwd=work, runner_temp=runner, external=external)
        traces = [json.loads(line) for line in (work / "trace").read_text().splitlines()]
        writes_path = work / "writes"
        writes = [json.loads(line) for line in writes_path.read_text().splitlines()] if writes_path.exists() else []
        self.assertIn(fixed.RESULT_NAME, collected)
        self.assertNotIn(fixed.MARKER_NAME, collected)
        all_text = [p.stdout + p.stderr for p in processes] + traces
        self.assertTrue(all(KEY not in value for value in all_text), "credential leaked to diagnostics")
        self.assertTrue(all(KEY.encode() not in value for value in collected.values()), "credential leaked to evidence")
        for path in runner.rglob("*"):
            if path.is_file():
                self.assertNotIn(KEY.encode(), path.read_bytes(), "credential leaked to private stage")
        return scenario, outputs, processes, traces, writes, collected, work

    def test_composite_order_and_exact_original_bytes_after_input_files_change(self):
        scenario, outputs, processes, trace, writes, files, work = self.invoke("inputs-mutated")
        self.assertEqual({"evidence-id": "202", "evidence-digest": "f" * 64}, outputs, [p.stderr for p in processes])
        self.assertEqual([
            "refresh run artifacts", "reconstruct graph", "verify exact attestation", "verify sealed v4",
            "verify sealed v4", "authorize", "exchange", "check tag", "check release", "check draft releases",
            "get NuGet index", "check NuGet", "create-only marker upload", "authenticate marker metadata",
            "request exact marker archive", "read marker storage without credentials", "create GitHub draft",
            *(f"upload {name}" for name in sorted(p.name for p in (work / "product").iterdir())),
            "push exact NuGet package", "verify NuGet", "publish GitHub draft", "verify tag", "upload terminal evidence",
        ], trace)
        self.assertEqual("POST", writes[0][0])
        self.assertEqual("PATCH", writes[-1][0])
        result = json.loads(files[fixed.RESULT_NAME])
        self.assertTrue(result["publication_started"])
        self.assertTrue(result["published"])
        self.assertEqual(77, result["github_release_id"])
        self.assertEqual(GOLDEN.read_bytes(), files[manifest.MANIFEST_PATH])
        self.assertEqual(scenario.bundle, files[manifest.ATTESTED_BUNDLE])
        expected_assets = {
            row["asset_name"]: scenario.members[row["path"]]
            for row in scenario.descriptor["files"] if row["asset_name"] is not None
        }
        expected_assets.update({
            "publication-candidate-40-1.zip": scenario.archive,
            fixed.CI_NAME: scenario.ci_raw,
            fixed.DESCRIPTOR_NAME: canonical.canonical_bytes(scenario.descriptor),
            manifest.MANIFEST_PATH: files[manifest.MANIFEST_PATH],
            manifest.ATTESTED_BUNDLE: scenario.bundle,
        })
        self.assertEqual(expected_assets, {p.name: p.read_bytes() for p in (work / "product").iterdir()})

    def test_preparation_refusals_never_request_credentials_or_write(self):
        for mode in ("gate-denied", "invalid-candidate", "invalid-ci", "nuget-user-denied",
                     "attestation-denied", "replay", "replay-stale-listing"):
            with self.subTest(mode=mode):
                _, outputs, _, trace, writes, files, _ = self.invoke(mode)
                self.assertIsNone(outputs)
                self.assertNotIn("exchange", trace)
                self.assertNotIn("create-only marker upload", trace)
                self.assertEqual([], writes)
                result = json.loads(files[fixed.RESULT_NAME])
                self.assertFalse(result["publication_started"])
                self.assertFalse(result["published"])

    def test_unacknowledged_start_never_writes_and_retains_sealed_evidence(self):
        before_upload = ("login-failed", "login-empty", "staged-asset-mutated", "tag", "release", "draft", "nuget")
        for mode in (*before_upload, "upload-failed", "no-upload-id", "no-upload-digest", "missing-metadata",
                     "metadata-id", "metadata-name", "metadata-expired", "metadata-digest", "metadata-run",
                     "metadata-candidate", "metadata-repository", "archive-digest", "wrong-member", "extra-member",
                     "wrong-attempt", "wrong-candidate", "wrong-marker", "untrusted-redirect", "second-redirect",
                     "probe-state-mutated"):
            with self.subTest(mode=mode):
                _, outputs, _, trace, writes, files, _ = self.invoke(mode)
                self.assertIsNone(outputs)
                self.assertIn("exchange", trace)
                if mode in before_upload:
                    self.assertNotIn("create-only marker upload", trace)
                self.assertEqual([], writes)
                result = json.loads(files[fixed.RESULT_NAME])
                self.assertFalse(result["publication_started"])
                self.assertFalse(result["published"])
                self.assertIsNone(result["github_release_id"])
                self.assertIsNone(result["prepublication_denial"])
                self.assertEqual(GOLDEN.read_bytes(), files[manifest.MANIFEST_PATH])

    def test_product_failure_retains_started_state_and_known_draft(self):
        for mode in ("write-failure", "conflict"):
            with self.subTest(mode=mode):
                _, outputs, processes, trace, writes, files, _ = self.invoke(mode)
                self.assertIsNone(outputs)
                self.assertTrue(any(p.returncode for p in processes))
                self.assertLess(trace.index("read marker storage without credentials"), trace.index("create GitHub draft"))
                self.assertNotIn("publish GitHub draft", trace)
                self.assertTrue(writes)
                if mode == "conflict":
                    self.assertEqual([["PUT", PUSH]], [entry for entry in writes if entry[0] == "PUT"])
                result = json.loads(files[fixed.RESULT_NAME])
                self.assertTrue(result["publication_started"])
                self.assertFalse(result["published"])
                self.assertEqual(77, result["github_release_id"])
                self.assertEqual(GOLDEN.read_bytes(), files[manifest.MANIFEST_PATH])

    def test_asset_tampering_after_marker_keeps_acknowledged_start_without_writes(self):
        _, outputs, _, trace, writes, files, _ = self.invoke("post-marker-asset-mutated")
        self.assertIsNone(outputs)
        self.assertEqual([], writes)
        self.assertIn("read marker storage without credentials", trace)
        result = json.loads(files[fixed.RESULT_NAME])
        self.assertTrue(result["publication_started"])
        self.assertFalse(result["published"])
        self.assertIsNone(result["github_release_id"])

    def test_temporary_indexing_404_retries_only_the_read(self):
        _, outputs, processes, trace, writes, _, _ = self.invoke("indexing-delay")
        self.assertIsNotNone(outputs, [p.stderr for p in processes])
        self.assertIn("wait for NuGet indexing", trace)
        self.assertEqual([["PUT", PUSH]], [entry for entry in writes if entry[0] == "PUT"])


if __name__ == "__main__":
    sys.exit(_offline_process(*sys.argv[1:]))
