"""Refusal boundaries for shared rollout inputs and the Debug/source graph."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ci_debug_source as debug
import ci_rollout as rollout
from ci_config import ConfigError, validate_rollout, validate_coverlet
from ci_pipeline import PipelineError
from ci_prepared_oci import prepared_runtimes


class PreparedInputTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.workspace = self.root / "checkout"
        self.workspace.mkdir()

    def test_digest_pinned_rollout_and_typed_filters(self):
        def image(name, character):
            return f"docker.io/library/{name}@sha256:{character * 64}"
        settings = {"nodeImage": image("node", "a"), "sqlImage": image("sql", "b"),
                    "runtimeImages": [image("runtime", "c")]}
        self.assertEqual(settings, validate_rollout(settings))
        for mutation in ({"sqlImage": "docker.io/library/sql:latest"},
                         {"sqlImage": settings["sqlImage"].removeprefix("docker.io/")},
                         {"runtimeImages": [settings["nodeImage"]]}):
            with self.assertRaises(ConfigError):
                validate_rollout(settings | mutation)
        for filters in ({"exclude": ["--minimum-expected-tests"]}, {"excludeByFile": ["../src/**"]},
                        {"include": ["[Application]*,[]*"]}, {"skipAutoProps": "true"}, {"args": ["--filter"]}):
            with self.assertRaises(ConfigError):
                validate_coverlet({"collector": "coverlet-mtp", "filters": filters})

    def test_receipt_rejects_modified_archives_receipt_and_different_jobs(self):
        identity = {"source": "a" * 40, "repository": "Owner/Module", "run": "8", "attempt": "1", "job": "CI"}
        directory = self.root / "hexalith-prepared-inputs-fixture"
        directory.mkdir()
        archive = directory / "app.oci.tar"
        archive.write_bytes(b"fixture")
        receipt = directory / "receipt.json"
        receipt.write_text(json.dumps({"schema": "hexalith.prepared-inputs.v1", "identity": identity, "rollout": None,
                                       "oci": {"app": {"files": {"oci": {"path": archive.name,
                                                                        "sha256": rollout.file_digest(archive)}}}}}))
        digest = rollout.file_digest(receipt)
        with patch.object(rollout, "hosted_linux"), patch.object(rollout, "identity", return_value=identity) as job:
            with patch.dict(os.environ, {"RUNNER_TEMP": str(self.root)}):
                self.assertEqual(identity, rollout.verify(self.workspace, self.workspace, receipt, digest)["identity"])
                archive.write_bytes(b"modified")
                with self.assertRaisesRegex(PipelineError, "prepared input changed"):
                    rollout.verify(self.workspace, self.workspace, receipt, digest)
                archive.write_bytes(b"fixture")
                job.return_value = identity | {"attempt": "2"}
                with self.assertRaisesRegex(PipelineError, "source or job mismatch"):
                    rollout.verify(self.workspace, self.workspace, receipt, digest)
                with self.assertRaisesRegex(PipelineError, "receipt digest or path mismatch"):
                    rollout.verify(self.workspace, self.workspace, receipt, "a" * 64)

    def test_wrong_docker_digest_and_platform_cannot_satisfy_handoff(self):
        digest = "sha256:" + "a" * 64
        ref = f"docker.io/library/postgres:17@{digest}"
        selected = {"Id": "sha256:" + "b" * 64, "RepoDigests": [f"postgres@{digest}"],
                    "Os": "linux", "Architecture": "amd64"}
        with patch.object(rollout, "native", return_value=json.dumps(selected)) as process:
            self.assertEqual("linux/amd64", rollout.docker_image(self.workspace, ref)["platform"])
            for edit in ({"Architecture": "arm64"}, {"RepoDigests": [ref.replace("a" * 64, "c" * 64)]},
                         {"RepoDigests": [f"docker.io/other/postgres@{digest}"]},
                         {"RepoDigests": [f"quay.io/library/postgres@{digest}"]}):
                process.return_value = json.dumps(selected | edit)
                with self.assertRaisesRegex(PipelineError, "image identity mismatch"):
                    rollout.docker_image(self.workspace, ref)

    def test_rollout_handoff_revalidates_tool_bytes_and_local_image_identity(self):
        directory = self.root / "hexalith-prepared-inputs-fixture"
        directory.mkdir()
        tools = {}
        for name in ("kind", "kubectl", "dapr"):
            path = directory / name
            path.write_bytes(name.encode())
            tools[name] = {"path": name, "sha256": rollout.file_digest(path)}
        pins = [{"name": name, "sha256": tools[name]["sha256"]} for name in ("kind", "kubectl")]
        image = f"docker.io/library/sql@sha256:{'a' * 64}"
        expected = {"id": "sha256:" + "b" * 64, "platform": "linux/amd64"}
        receipt = directory / "receipt.json"
        receipt.write_text(json.dumps({"schema": "hexalith.prepared-inputs.v1", "identity": {}, "oci": {},
                                       "rollout": {"tools": tools, "images": {image: expected}}}))
        digest = rollout.file_digest(receipt)
        with (patch.dict(os.environ, {"RUNNER_TEMP": str(self.root)}), patch.object(rollout, "hosted_linux"),
              patch.object(rollout, "identity", return_value={}),
              patch("qualification_tools.read_manifest", return_value=pins),
              patch.object(rollout, "docker_image", return_value=expected) as inspect):
            rollout.verify(self.workspace, self.workspace, receipt, digest)
            (directory / "kind").write_bytes(b"not kind")
            with self.assertRaisesRegex(PipelineError, "prepared input changed: kind"):
                rollout.verify(self.workspace, self.workspace, receipt, digest)
            (directory / "kind").write_bytes(b"kind")
            inspect.return_value = expected | {"id": "sha256:" + "f" * 64}
            with self.assertRaisesRegex(PipelineError, "prepared rollout image changed"):
                rollout.verify(self.workspace, self.workspace, receipt, digest)

    def test_prepared_oci_keeps_the_container_runtime_abi(self):
        declarations = dict.fromkeys(("ContainerRuntimeIdentifiers", "ContainerRuntimeIdentifier",
                                      "RuntimeIdentifiers", "RuntimeIdentifier"), "")
        musl = ("linux-musl-x64", "linux-musl-arm64")
        glibc = ("linux-x64", "linux-arm64")
        self.assertEqual(musl, prepared_runtimes(
            declarations, "registry.example:5000/runtime:11.0-alpine@sha256:" + "a" * 64))
        self.assertEqual(glibc, prepared_runtimes(declarations, "registry.example/runtime:11.0"))
        self.assertEqual(musl, prepared_runtimes(
            declarations | {"ContainerRuntimeIdentifiers": ";".join(reversed(musl))},
            "registry.example/custom-base@sha256:" + "b" * 64))
        with self.assertRaisesRegex(PipelineError, "consistent Linux"):
            prepared_runtimes(declarations | {"ContainerRuntimeIdentifiers": "linux-x64;linux-musl-arm64"}, "")

    def test_evaluated_debug_reference_must_be_contained_and_committed(self):
        def commit(repo, filename):
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / filename).write_text("<Project/>")
            subprocess.run(["git", "-C", str(repo), "add", filename], check=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                            "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                            "commit", "-qm", "test: prepare graph fixture"], check=True)

        commit(self.workspace, "Test.csproj")
        source = self.root / "ambient"
        source.mkdir()
        commit(source, "Dependency.csproj")
        test, dependency = self.workspace / "Test.csproj", source / "Dependency.csproj"
        artifacts = self.root / "artifacts"
        values = {"UseHexalithProjectReferences": "true", "Configuration": "Debug", "IsTestProject": "true",
                  "NETCoreSdkVersion": "11.0.100", "TargetFrameworks": "", "PackageId": "Test",
                  "ProjectAssetsFile": str(artifacts / "Test/project.assets.json")}
        with patch.object(debug, "evaluation", return_value=(values, {dependency})):
            with self.assertRaisesRegex(PipelineError, "escapes its declared checkout"):
                debug.evaluate_graph(self.workspace, test, {}, artifacts, [])
        with patch.object(debug, "evaluation", return_value=(values | {"Configuration": "Release"}, set())):
            with self.assertRaisesRegex(PipelineError, "evaluated SDK"):
                debug.evaluate_graph(self.workspace, test, {}, artifacts, [])
        with patch.object(debug, "evaluation", return_value=(values | {"NETCoreSdkVersion": "11.0.101"}, set())):
            self.assertIn(test, debug.evaluate_graph(self.workspace, test, {}, artifacts, []))
        with patch.object(debug, "evaluation", return_value=(values | {"NETCoreSdkVersion": "10.0.404"}, set())):
            with self.assertRaisesRegex(PipelineError, "evaluated SDK"):
                debug.evaluate_graph(self.workspace, test, {}, artifacts, [])

    def test_debug_gitlink_requires_the_committed_declaration_and_same_index_and_checkout(self):
        root = self.workspace
        relative = "references/Source répo"
        dependency = root / relative
        dependency.mkdir(parents=True)
        for repo in (root, dependency):
            debug.git(repo, "init", "-q")
        identity = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false")
        debug.git(dependency, *identity, "commit", "--allow-empty", "-qm", "test: record exact dependency")
        expected = debug.revision(dependency)
        (root / ".gitmodules").write_text(f'[submodule "source"]\n\tpath = {relative}\n\turl = ../source.git\n')
        debug.git(root, "add", ".gitmodules")
        debug.git(root, "update-index", "--add", "--cacheinfo", f"160000,{expected},{relative}")
        debug.git(root, *identity, "commit", "-qm", "test: record direct dependency")
        self.assertEqual(expected, debug.direct_gitlink(root, relative))
        with self.assertRaisesRegex(PipelineError, "no unique committed direct submodule"):
            debug.direct_gitlink(root, "references/Unlisted", checked_out=False)
        debug.git(dependency, *identity, "commit", "--allow-empty", "-qm", "test: move dependency checkout")
        with self.assertRaisesRegex(PipelineError, "not a clean, exact checkout"):
            debug.direct_gitlink(root, relative)
        debug.git(root, "update-index", "--cacheinfo", f"160000,{debug.revision(dependency)},{relative}")
        with self.assertRaisesRegex(PipelineError, "committed direct gitlink and index mismatch"):
            debug.direct_gitlink(root, relative, checked_out=False)

    def test_assets_reject_package_fallback_even_if_evaluated_reference_was_real(self):
        dependency = self.workspace / "references/product/Product.csproj"
        test = self.workspace / "Test.csproj"
        assets = self.root / "project.assets.json"
        assets.write_text(json.dumps({"project": {"restore": {"projectPath": str(test), "frameworks": {"net11.0": {
            "projectReferences": {str(dependency): {"projectPath": str(dependency)}}}}}},
            "libraries": {"Product/1.0": {"type": "package"}}}))
        graph = {test: ({dependency}, assets, "Test"), dependency: (set(), self.root / "other.json", "Product")}
        with self.assertRaisesRegex(PipelineError, "different project/package graph"):
            debug.verify_restore(graph, {dependency.parent: "a" * 40})

    def test_source_edge_must_add_a_reachable_project_beyond_the_package_graph(self):
        test = self.workspace / "Test.csproj"
        library = self.workspace / "Local.csproj"
        dependency = self.workspace / "references/product/Product.csproj"
        dependencies = {dependency.parent: "a" * 40}
        source_graph = {test: ({library}, None, "Test"), library: ({dependency}, None, "Local"),
                        dependency: (set(), None, "Product")}
        package_graph = {test: {library}, library: set(), dependency: set()}

        def evaluate(root, project, flags, *, debug):
            self.assertFalse(debug)
            return {}, package_graph[project]

        with patch.object(debug, "owned_project"), patch.object(debug, "graph_references", side_effect=evaluate):
            debug.prove_source_selection(self.workspace, test, source_graph, dependencies, has_source_only=True)
            package_graph[library].add(dependency)
            with self.assertRaisesRegex(PipelineError, "no source-selected project reference"):
                debug.prove_source_selection(self.workspace, test, source_graph, dependencies, has_source_only=True)

    def test_dapr_cli_version_allows_trailing_whitespace_only(self):
        manifest = []
        settings = {
            "nodeImage": "docker.io/library/node@sha256:" + "a" * 64,
            "sqlImage": "docker.io/library/sql@sha256:" + "b" * 64,
            "runtimeImages": ["docker.io/library/runtime@sha256:" + "c" * 64],
        }
        out_dir = self.root / "out"
        out_dir.mkdir()
        tools_dir = out_dir / "tools"
        tools_dir.mkdir()
        dapr_bin = tools_dir / "dapr"
        dapr_bin.write_bytes(b"#!/bin/sh\n")
        dapr_bin.chmod(0o700)
        with (
            patch.object(rollout, "require_native_tools"),
            patch("qualification_tools.read_manifest", return_value=manifest),
            patch("qualification_tools.stage", return_value={"directory": str(tools_dir)}),
            patch("ci_environment.dapr_versions", return_value=("1.19.3", "1.19.1")),
            patch("ci_environment.download_dapr_cli", return_value=(dapr_bin, "1.19.3")),
            patch.object(rollout, "docker_image", return_value={"id": "sha256:" + "d" * 64}),
        ):
            def fake_native(_root, args, _timeout=20):
                if args[-1] == "--version":
                    return "CLI version: 1.19.1 \nRuntime version: 1.19.3"
                return ""
            with patch.object(rollout, "native", side_effect=fake_native):
                result = rollout.build_rollout(self.workspace, settings, out_dir, shared_dapr=False)
                self.assertIn("dapr", result["tools"])
            def wrong_native(_root, args, _timeout=20):
                if args[-1] == "--version":
                    return "CLI version: 1.19.10 \nRuntime version: 1.19.3"
                return ""
            with patch.object(rollout, "native", side_effect=wrong_native):
                with self.assertRaisesRegex(PipelineError, "Dapr CLI reported a different version"):
                    rollout.build_rollout(self.workspace, settings, out_dir, shared_dapr=False)

    def test_prepare_inputs_accepts_crlf_checkout_of_committed_ci_declaration(self):
        import ci_environment
        repo = self.root / "crlf-repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
        (repo / ".github").mkdir()
        cfg = repo / ".github/hexalith-ci.json"
        lf_bytes = b"{\n  \"solution\": \"App.slnx\"\n}\n"
        cfg.write_bytes(lf_bytes)
        subprocess.run(["git", "-C", str(repo), "add", ".github/hexalith-ci.json"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "chore: initial"], check=True)
        cfg.write_bytes(lf_bytes.replace(b"\n", b"\r\n"))
        fake_prepared = type("P", (), {"solution": "App.slnx", "document": {}})()
        with (
            patch.object(sys, "argv", ["ci_environment.py", "--workspace", str(repo), "--phase", "prepare-inputs", "--solution", "App.slnx"]),
            patch("ci_pipeline.prepare_config", return_value=fake_prepared),
            patch("ci_rollout.prepare") as mock_prepare,
        ):
            self.assertEqual(0, ci_environment.main())
            mock_prepare.assert_called_once()
        cfg.write_bytes(lf_bytes.replace(b"App.slnx", b"Other.slnx"))
        with patch.object(sys, "argv", ["ci_environment.py", "--workspace", str(repo), "--phase", "prepare-inputs", "--solution", "App.slnx"]):
            self.assertEqual(1, ci_environment.main())


if __name__ == "__main__":
    unittest.main()
