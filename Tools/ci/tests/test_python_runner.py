"""Prove explicit groups execute under the selected Python and preserve failures."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "run_python_tests.py"
SPEC = importlib.util.spec_from_file_location("quality_python_runner", SCRIPT)
RUNNER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RUNNER)


class PythonRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="builds-suite-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        for directory in ("Tools", "Github/fixture/tests", "Tools/ci/tests"):
            (self.root / directory).mkdir(parents=True, exist_ok=True)
        self.log = self.root / "executions.jsonl"

    def script(self, path, *, unit=False, code=0):
        action = (f"with open({str(self.log)!r}, 'a') as log: "
                  f"log.write(json.dumps([{path!r}, sys.executable, os.getcwd()]) + '\\n')")
        content = "import json, os, sys\n"
        if unit:
            content += ("import unittest\nclass ExecutedTest(unittest.TestCase):\n"
                        "    def test_behavior(self):\n"
                        f"        {action}\n"
                        f"        self.assertEqual(0, {code})\n")
        else:
            content += action + f"\nraise SystemExit({code})\n"
        (self.root / path).write_text(content)

    def test_hyphen_underscore_assertion_and_discovery_groups_run_with_same_interpreter(self):
        paths = ("Tools/test-hyphen.py", "Tools/test_assertions.py", "Github/fixture/tests/test_nested.py",
                 "Tools/ci/tests/test_quality.py")
        for path in paths:
            self.script(path, unit="/tests/" in path)
        with contextlib.redirect_stdout(io.StringIO()):
            result = RUNNER.run(self.root)
        self.assertEqual(0, result)
        records = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual(set(paths), {row[0] for row in records})
        self.assertEqual({sys.executable}, {row[1] for row in records})
        for path, _, cwd in records:
            expected = self.root / Path(path).parent if "/tests/" in path else self.root
            self.assertEqual(str(expected), cwd)

    def test_failure_in_assertion_script_fails_suite_and_other_groups_still_run(self):
        self.script("Tools/test_failure.py", code=17)
        self.script("Tools/test_next.py")
        self.script("Github/fixture/tests/test_success.py", unit=True)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as errors:
            result = RUNNER.run(self.root)
        self.assertEqual(1, result)
        self.assertIn("FAILED (17)", errors.getvalue())
        records = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual(3, len(records))

    def test_failure_in_discovered_group_fails_suite(self):
        self.script("Github/fixture/tests/test_failure.py", unit=True, code=1)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(1, RUNNER.run(self.root))

    def test_missing_required_group_refuses_partial_suite(self):
        (self.root / "Tools/ci/tests").rmdir()
        with self.assertRaisesRegex(ValueError, "Missing Python test group"):
            RUNNER.commands(self.root)

    def test_setup_class_runs_once_while_stateless_classes_shard_and_load_tests_is_preserved(self):
        self.script("Tools/ci/tests/test_quality.py", unit=True)
        setup_log = self.root / "setup-class.log"
        load_tests_log = self.root / "load-tests.log"
        (self.root / "Github/fixture/tests/test_sharding.py").write_text(
            "import json, os, sys, unittest\n"
            f"LOG = {str(self.log)!r}\n"
            f"SETUP_LOG = {str(setup_log)!r}\n"
            "class WithSetupClass(unittest.TestCase):\n"
            "    @classmethod\n"
            "    def setUpClass(cls):\n"
            "        with open(SETUP_LOG, 'a') as handle:\n"
            "            handle.write('setup\\n')\n"
            + "".join(
                f"    def test_setup_{i}(self):\n"
                f"        with open(LOG, 'a') as handle: handle.write(json.dumps(['setup_{i}', os.getpid()]) + '\\n')\n"
                for i in range(6)
            )
            + "class StatelessMany(unittest.TestCase):\n"
            + "".join(
                f"    def test_many_{i}(self):\n"
                f"        with open(LOG, 'a') as handle: handle.write(json.dumps(['many_{i}', os.getpid()]) + '\\n')\n"
                for i in range(10)
            )
        )
        (self.root / "Github/fixture/tests/test_custom_loader.py").write_text(
            "import unittest\n"
            f"LOAD_LOG = {str(load_tests_log)!r}\n"
            "def load_tests(loader, tests, pattern):\n"
            "    def custom():\n"
            "        with open(LOAD_LOG, 'a') as handle:\n"
            "            handle.write('loaded\\n')\n"
            "    return unittest.TestSuite([unittest.FunctionTestCase(custom)])\n"
        )
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            result = RUNNER.run(self.root, max_workers=4)
        self.assertEqual(0, result)
        # setUpClass must execute exactly once across all 6 methods.
        self.assertEqual(["setup"], setup_log.read_text().splitlines())
        # Custom load_tests returning FunctionTestCase must execute cleanly.
        self.assertEqual(["loaded"], load_tests_log.read_text().splitlines())
        records = [json.loads(line) for line in self.log.read_text().splitlines()]
        names = {row[0] for row in records}
        self.assertEqual(
            {"Tools/ci/tests/test_quality.py"} | {f"setup_{i}" for i in range(6)} | {f"many_{i}" for i in range(10)},
            names,
        )
        # StatelessMany (10 methods > SHARD_SIZE=4) splits across multiple worker processes.
        many_pids = {row[1] for row in records if row[0].startswith("many_")}
        self.assertGreater(len(many_pids), 1)

    def test_sequential_mode_and_invalid_max_workers(self):
        self.script("Github/fixture/tests/test_seq.py", unit=True)
        self.script("Tools/ci/tests/test_quality.py", unit=True)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(0, RUNNER.run(self.root, sequential=True))
        with self.assertRaisesRegex(ValueError, "max_workers"):
            RUNNER.run(self.root, max_workers=0)


if __name__ == "__main__":
    unittest.main()
