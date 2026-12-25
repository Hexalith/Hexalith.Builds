"""Fast Builds-side unit tests for works_staging and prepare_works_package_inputs."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

LIB = Path(__file__).resolve().parents[1]
PREPARE = LIB.parent / "prepare"
for directory in (str(LIB), str(PREPARE)):
    if directory not in sys.path:
        sys.path.insert(0, directory)

import prepare_linux
import works_staging as staging


class WorksStagingUnitTests(unittest.TestCase):
    def test_physical_and_read_refuse_missing_symlink_and_hardlink(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            with self.assertRaisesRegex(ValueError, "physical-path"):
                staging.physical(root / "missing")
            with self.assertRaisesRegex(ValueError, "physical-path"):
                staging.physical(Path("relative/path"))
            regular = root / "file.txt"
            regular.write_bytes(b"hello")
            self.assertEqual(staging.read(regular), b"hello")
            link = root / "symlink.txt"
            link.symlink_to(regular)
            with self.assertRaisesRegex(ValueError, "physical-path"):
                staging.read(link)
            hard = root / "hardlink.txt"
            os.link(regular, hard)
            with self.assertRaisesRegex(ValueError, "regular-file"):
                staging.read(regular)
            hard.unlink()
            with self.assertRaisesRegex(ValueError, "regular-file"):
                staging.read(regular, limit=2)

    def test_producer_metadata_rejects_nested_dtd_and_duplicates(self):
        commit = "a" * 40
        valid = (
            '<package><metadata><id>Hexalith.Works.Server</id><version>2.0.0</version>'
            f'<repository url="https://github.com/Hexalith/Hexalith.Works" commit="{commit}" />'
            "</metadata></package>"
        ).encode()
        staging.producer_metadata({"Hexalith.Works.Server.nuspec": valid},
                                  "Hexalith.Works.Server", "2.0.0", "Works", commit)
        for bad in (
            {"sub/Hexalith.Works.Server.nuspec": valid},
            {"Hexalith.Works.Server.nuspec": b"<!DOCTYPE package>" + valid},
            {"Hexalith.Works.Server.nuspec": b"<package></package>"},
            {"Hexalith.Works.Server.nuspec": (
                '<package><metadata><id>Hexalith.Works.Server</id><id>Other</id><version>2.0.0</version>'
                f'<repository url="https://github.com/Hexalith/Hexalith.Works" commit="{commit}" />'
                "</metadata></package>"
            ).encode()},
        ):
            with self.assertRaisesRegex(ValueError, "package-producer"):
                staging.producer_metadata(bad, "Hexalith.Works.Server", "2.0.0", "Works", commit)

    def test_check_sentinel_enforces_24h_window_and_rejects_future_or_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            sdk = root / staging.SDK
            sdk.mkdir(parents=True)
            sentinel = sdk / ".sentinel"
            sentinel.touch()
            mtime = sentinel.stat().st_mtime
            with patch.object(staging.time, "time", return_value=mtime + 100):
                self.assertEqual(staging.check_sentinel(root), mtime)
            for now in (mtime - 1, mtime + 86400):
                with patch.object(staging.time, "time", return_value=now), \
                        self.assertRaisesRegex(ValueError, "sdk-advisory"):
                    staging.check_sentinel(root)
            sentinel.unlink()
            with self.assertRaisesRegex(ValueError, "sdk-advisory"):
                staging.check_sentinel(root)
            target = root / "other"
            target.touch()
            sentinel.symlink_to(target)
            with self.assertRaisesRegex(ValueError, "sdk-advisory"):
                staging.check_sentinel(root)

    def test_composite_step_validates_closed_schema(self):
        valid = {"runs": {"using": "composite", "steps": [{"name": "Run", "shell": "bash", "run": "echo ok"}]}}
        self.assertEqual(staging.composite_step(lambda _: valid, b"ignored"), "echo ok")
        for bad in (
            {},
            {"runs": {"using": "node20", "steps": [{"name": "Run", "shell": "bash", "run": "echo ok"}]}},
            {"runs": {"using": "composite", "steps": []}},
            {"runs": {"using": "composite", "steps": [{"name": "Run", "shell": "pwsh", "run": "echo ok"}]}},
            {"runs": {"using": "composite", "steps": [{"name": "Run", "shell": "bash", "run": "echo ok", "env": {}}]}},
        ):
            with self.assertRaisesRegex(ValueError, "composite"):
                staging.composite_step(lambda _: bad, b"ignored")

    def test_receive_rejects_forged_envelope_even_with_matching_receipt_digest(self):
        archive = b"archive-bytes"
        archive_hash = staging.digest(archive)
        ledger = f"{archive_hash}  Hexalith.Works.Server.99.0.1.nupkg\n".encode()
        ledger_hash = staging.digest(ledger)
        base = {
            "attempt": "attempt-1",
            "ledger": ledger_hash,
            "qualifying": False,
            "publication": "withheld",
            "archives": {"Hexalith.Works.Server.99.0.1.nupkg": archive_hash},
        }
        good_report = staging.encode(base)
        good_receipt = staging.Receipt("attempt-1", staging.digest(good_report), ledger_hash)
        good_evidence = staging.Evidence(good_report, ledger, {"Hexalith.Works.Server.99.0.1.nupkg": archive})
        self.assertEqual(staging.receive(good_receipt, good_evidence)["attempt"], "attempt-1")
        for mutated in (
            dict(base, qualifying=True),
            dict(base, publication="published"),
            dict(base, attempt="attempt-2"),
            dict(base, ledger="0" * 64),
        ):
            raw = staging.encode(mutated)
            forged_receipt = staging.Receipt("attempt-1", staging.digest(raw), ledger_hash)
            forged_evidence = staging.Evidence(raw, ledger, good_evidence.archives)
            with self.assertRaisesRegex(ValueError, "attempt"):
                staging.receive(forged_receipt, forged_evidence)

    def test_attempts_supersession_and_failed_retry_invalidation(self):
        attempts = staging.Attempts()
        first_id = attempts.begin()
        first_receipt = staging.Receipt(first_id, "a" * 64, "b" * 64)
        attempts.begin()
        with self.assertRaisesRegex(ValueError, "superseded"):
            attempts.complete(first_receipt)
        self.assertIsNone(attempts.receipt)
        second_id = attempts.begin()
        second_receipt = staging.Receipt(second_id, "a" * 64, "b" * 64)
        attempts.complete(second_receipt)
        self.assertEqual(attempts.receipt, second_receipt)
        attempts.begin()
        self.assertIsNone(attempts.receipt)
        with self.assertRaisesRegex(ValueError, "stale-evidence"):
            attempts.consume(staging.Evidence(b"{}", b"", {}))

    def test_retire_tree_removes_readonly_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            outside = base / "outside.txt"
            outside.write_text("keep")
            root = base / "job"
            ro500 = root / "ro500"
            ro500.mkdir(parents=True)
            (ro500 / "file").write_text("data")
            (ro500 / "link").symlink_to(outside)
            (ro500 / "file").chmod(0o400)
            ro500.chmod(0o500)
            ro400 = root / "ro400"
            (ro400 / "sub").mkdir(parents=True)
            (ro400 / "sub/item").write_text("sub")
            ro400.chmod(0o400)
            ro000 = root / "ro000"
            ro000.mkdir(parents=True)
            (ro000 / "hidden").write_text("hidden")
            ro000.chmod(0o000)
            staging.retire_tree(root)
            self.assertFalse(root.exists())
            self.assertEqual(outside.read_text(), "keep")

    def test_execute_requires_private_pid_namespace(self):
        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory).resolve()
            env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
            digest_hex = hashlib.sha256(b"ok").hexdigest()
            options = ["--user", "--map-root-user"] if os.geteuid() else []
            probe = subprocess.run(
                ["unshare", *options, "--pid", "--fork", "--kill-child=KILL", "--mount-proc", "true"],
                cwd=cwd, env=env, capture_output=True, timeout=15, check=False,
            )
            # Some CI kernels deny user namespaces. In that case the composite must never start.
            step = f"touch started; test $$ -eq 1; echo works-package-report {digest_hex}"
            if probe.returncode and b"Operation not permitted" in probe.stderr:
                with self.assertRaisesRegex(ValueError, "action-refused process"):
                    staging.execute(cwd, step, env, timeout=15)
                self.assertFalse((cwd / "started").exists())
            else:
                self.assertEqual(probe.returncode, 0, probe.stderr)
                self.assertEqual(staging.execute(cwd, step, env, timeout=15), digest_hex)
                self.assertTrue((cwd / "started").exists())

    def test_execute_enforces_marker_empty_stderr_and_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory).resolve()

            def collect(step, timeout=15, max_output=4096):
                process = subprocess.Popen(
                    ["bash", "-eu", "-o", "pipefail", "-c", step],
                    cwd=cwd, env={"PATH": "/usr/bin:/bin"}, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                try:
                    return staging._collect_result(process, time.monotonic() + timeout, max_output)
                finally:
                    self.assertIsNotNone(process.poll())
                    self.assertTrue(process.stdout.closed and process.stderr.closed)

            digest_hex = hashlib.sha256(b"ok").hexdigest()
            marker = f"echo works-package-report {digest_hex}"
            self.assertEqual(collect(marker), digest_hex)
            with self.assertRaisesRegex(ValueError, "action-refused marker"):
                collect("echo no-marker")
            with self.assertRaisesRegex(ValueError, "action-refused marker"):
                collect(f"{marker}; {marker}")
            with self.assertRaisesRegex(ValueError, "action-refused process"):
                collect("exit 1")
            with self.assertRaisesRegex(ValueError, "action-refused stage-replaced"):
                collect("echo 'ValueError: stage-replaced' >&2; exit 1")
            with self.assertRaisesRegex(ValueError, "action-refused timeout"):
                collect("exec sleep 30", timeout=1)
            with self.assertRaisesRegex(ValueError, "action-refused output-limit"):
                collect(marker, max_output=10)

    def test_prepare_refuses_prefilled_env_and_non_private_scratch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            scratch = root / "scratch"
            scratch.mkdir(mode=0o755)
            os.chmod(scratch, 0o755)
            coord = root / "coord"
            repos = root / "repos"
            coord.mkdir()
            repos.mkdir()
            attempts = staging.Attempts()
            with patch.dict(os.environ, {"TMPDIR": str(scratch), "WORKS_INPUTS": "x"}), \
                    self.assertRaisesRegex(ValueError, "prefilled"):
                prepare_linux.prepare_works_package_inputs(
                    coordinator=coord, inputs=b"{}", repos=repos, reader=object(),
                    parse_action=lambda _: {}, scratch=scratch, cache=root, attempts=attempts,
                )
            with patch.dict(os.environ, {"TMPDIR": str(scratch)}, clear=False), \
                    self.assertRaisesRegex(ValueError, "job-root"):
                prepare_linux.prepare_works_package_inputs(
                    coordinator=coord, inputs=b"{}", repos=repos, reader=object(),
                    parse_action=lambda _: {}, scratch=scratch, cache=root, attempts=attempts,
                )


if __name__ == "__main__":
    unittest.main()
