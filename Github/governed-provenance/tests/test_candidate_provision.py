"""Exercise the protected Builds mirror with three signed fixture ZIPs."""
import base64
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import candidate_consumer as controller
import candidate_provision as provision

q = provision.q
FIXTURES = provision.BUILDS / "test/fixtures/module"
REVISION = "a" * 40


def contents(raw):
    return {"type": "file", "encoding": "base64", "content": base64.b64encode(raw).decode()}


class ProvisionTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.trust = self.root / "candidate-trust"
        self.vector = json.loads((FIXTURES / "tool-qualification-v1.json").read_bytes())
        self.entry = json.loads((FIXTURES / "candidate-observations-v1.json").read_bytes())
        self.entry.update(Repository="Hexalith/Hexalith.Memories", ModuleId="memories",
                          WorkflowSha="f"*40, ToolVersion="6.99.1")
        self.branch = dict(name="main", protected=True, commit=dict(sha="c"*40))
        self.reads = 0
        self.paths = []
        self.enterContext(patch.object(provision, "read", self.read))
        self.enterContext(patch.object(q, "ROOT", self.trust))

    def read(self, path, token):
        self.assertEqual(token, "fixture")
        self.paths.append(path)
        if path == provision.BRANCH:
            return self.branch
        root = f"repos/{q.BUILDS}/contents/Tools/tool-qualification/"
        if path == root + "memories.policy.json?ref=" + "c"*40:
            return contents(q.encode(self.vector["policy"]))
        for kind in q.KINDS:
            if path == root + kind + ".zip?ref=" + "c"*40:
                return contents(base64.b64decode(self.vector["archives"][kind]))
        if path == q.ACTIVE:
            self.reads += 1
            return contents(q.encode(dict(schema="hexalith.tool-publications.v1", records=self.vector["records"])))
        return self.vector["api"][path]

    def stage(self):
        provision.stage(self.trust, self.entry, REVISION, "fixture")

    def test_exact_public_files_then_independent_revocation(self):
        self.stage()
        self.assertEqual(self.reads, 2)
        self.assertFalse(any(path.endswith("/zip") for path in self.paths))
        for kind in q.KINDS:
            repo = q.BUILDS if kind == "buildsAdoption" else q.PLATFORM
            artifact = self.vector["records"][kind]["artifactId"]
            self.assertIn(f"repos/{repo}/actions/artifacts/{artifact}", self.paths)
        self.assertEqual({p.name for p in self.trust.iterdir()}, {"policy.json", *(k+".zip" for k in q.KINDS)})
        for kind in q.KINDS:
            self.assertEqual((self.trust/(kind+".zip")).read_bytes(), base64.b64decode(self.vector["archives"][kind]))
        provision.recheck("fixture")
        with self.assertRaises(FileExistsError):
            self.stage()
        self.vector["policy"]["candidate"]["committedRevision"] = "b"*40
        with self.assertRaises(ValueError):
            provision.recheck("fixture")

    def test_missing_mirror_has_no_artifact_download_fallback(self):
        for kind in q.KINDS:
            with self.subTest(kind=kind), patch.dict(self.vector["archives"]):
                del self.vector["archives"][kind]
                with self.assertRaises(KeyError):
                    provision.stage(self.root/kind, self.entry, REVISION, "fixture")
                self.assertFalse((self.root/kind/"policy.json").exists())
                self.assertFalse(any(path.endswith("/zip") for path in self.paths))

    def test_mirror_change_alone_withdraws_approval(self):
        self.stage()
        for kind in q.KINDS:
            with self.subTest(kind=kind), patch.dict(self.vector["archives"], {kind: "WA=="}):
                with self.assertRaises(ValueError):
                    provision.recheck("fixture")

    def test_valid_mirror_cannot_replace_an_expired_original(self):
        for kind in q.KINDS:
            repo = self.vector["policy"]["issuers"][kind]["origin"]["repository"]
            artifact = self.vector["records"][kind]["artifactId"]
            metadata = self.vector["api"][f"repos/{repo}/actions/artifacts/{artifact}"]
            with self.subTest(kind=kind), patch.dict(metadata, expired=True), self.assertRaises(ValueError):
                provision.stage(self.root/kind, self.entry, REVISION, "fixture")
            self.assertFalse((self.root/kind/"policy.json").exists())

    def test_moving_branch_cannot_mix_revisions(self):
        def advance(path, token):
            result = self.read(path, token)
            if "memories.policy.json" in path:
                self.branch["commit"]["sha"] = "d"*40
            return result
        with patch.object(provision, "read", advance), self.assertRaises(KeyError):
            self.stage()
        for kind in q.KINDS:
            self.assertIn(f"repos/{q.BUILDS}/contents/Tools/tool-qualification/{kind}.zip?ref=" + "c"*40,
                          self.paths)
        self.assertFalse((self.trust/"policy.json").exists())

    def test_wrong_trust_source_owner_workflow_revision_or_acceptance_refuses(self):
        review = self.vector["policy"]["candidate"]
        for obj, change in [(self.branch, dict(protected=False)), (self.branch, dict(name="other")),
                            (review, dict(committedRevision="b"*40)), (review, dict(platformAcceptance="stale")),
                            (self.entry, dict(WorkflowSha="e"*40)), (self.entry, dict(ToolVersion="6.25.0")),
                            (self.entry, dict(Repository="Hexalith/Other"))]:
            with self.subTest(change=change), patch.dict(obj, change), self.assertRaises(ValueError):
                self.stage()
        self.assertFalse(self.trust.exists())

    def test_same_id_with_different_archive_or_inactive_publication_refuses(self):
        for kind in q.KINDS:
            for field, change in [("archives", {kind: "WA=="}), ("records", {kind: dict(
                    self.vector["records"][kind], status="revoked")})]:
                with self.subTest(kind=kind, field=field), patch.dict(self.vector[field], change), self.assertRaises(ValueError):
                    provision.stage(self.root/(kind+field), self.entry, REVISION, "fixture")
                self.assertFalse((self.root/(kind+field)/"policy.json").exists())

    def test_worker_and_validator_stop_before_launch_on_unavailable_approval(self):
        evidence = self.root / "TestResults/candidate"
        evidence.mkdir(parents=True)
        (evidence / "cleanup.json").write_bytes(q.encode(dict(verified=True, allocated=True, jobStatus="success")))
        with patch.dict(os.environ, GITHUB_WORKSPACE=self.temp, RUNNER_TEMP=self.temp, GH_TOKEN="fixture"), \
                patch.object(controller, "enrollment", return_value=self.entry), \
                patch.object(controller, "worker") as worker, patch.object(controller.subprocess, "run") as run:
            for phase in ("run", "validate"):
                self.assertEqual(controller.main(phase), "HXP301 tool-qualification-authentication-unavailable")
            worker.assert_not_called()
            run.assert_not_called()

    def test_staged_packages_exclude_private_outputs_and_check_archive_and_executables(self):
        pins = self.entry["Suite"]["ReleasedArchives"]
        for name in pins:
            pins[name] = base64.b64encode(hashlib.sha512(name.lower().encode()).digest()).decode()

        def restore(command, cwd, **kwargs):
            self.assertEqual(command[command.index("--configfile")+1], str(provision.BUILDS/"NuGet.ci.Config"))
            rows = ET.parse(cwd/"prerequisites.csproj").findall(".//PackageDownload")
            self.assertEqual({node.get("Include") for node in rows}, set(pins) | set(provision.ASPIRE))
            for node in rows:
                name, version = node.get("Include").lower(), node.get("Version")[1:-1]
                target = cwd/"packages"/name/version
                (target/"tools").mkdir(parents=True)
                if name in provision.ASPIRE:
                    exe = target/"tools"/provision.ASPIRE[name]
                    exe.write_bytes(b"fixture")
                    exe.chmod(0o600 if cwd.name == "noexec" else 0o700)
                else:
                    (target/f"{name}.{version}.nupkg").write_bytes(b"other" if cwd.name == "changed" else name.encode())

        with patch.object(provision.subprocess, "run", side_effect=restore) as dotnet:
            provision.restore(self.root/"valid", self.entry)
            for case in ("changed", "noexec"):
                with self.subTest(case=case), self.assertRaises(ValueError):
                    provision.restore(self.root/case, self.entry)
            pins.pop(next(iter(pins)))
            with self.assertRaises(ValueError):
                provision.restore(self.root/"missing", self.entry)
            self.assertEqual(dotnet.call_count, 3)
