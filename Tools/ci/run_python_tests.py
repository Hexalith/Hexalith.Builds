#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = ["PyYAML==6.0.3", "jsonschema==4.26.0"]
# ///
"""Run each retained Python test group with this exact interpreter, failing closed."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MAX_WORKERS = 8
SHARD_SIZE = 5
SEQUENTIAL_ENV = "HEXALITH_PYTHON_TESTS_SEQUENTIAL"
MAX_WORKERS_ENV = "HEXALITH_PYTHON_TESTS_MAX_WORKERS"

_DISCOVER_SCRIPT = r"""
import json
from pathlib import Path
import sys
import unittest

directory = Path(sys.argv[1]).resolve()
has_subdirs = any(
    entry.is_dir() and not entry.name.startswith((".", "__")) and any(entry.rglob("test*.py"))
    for entry in directory.iterdir()
)

def inspect_suite(suite, expected_module=None):
    whole = False
    classes = {}

    def walk(item):
        nonlocal whole
        if isinstance(item, unittest.TestSuite):
            for child in item:
                walk(child)
            return
        cls = type(item)
        mod_name = cls.__module__
        if (
            not isinstance(item, unittest.TestCase)
            or mod_name.startswith("unittest.")
            or cls.__name__ == "_FailedTest"
        ):
            whole = True
            return
        if expected_module is not None and mod_name != expected_module:
            whole = True
            return
        module = sys.modules.get(mod_name)
        if module is None:
            whole = True
            return
        if any(callable(getattr(module, hook, None)) for hook in ("load_tests", "setUpModule", "tearDownModule")):
            whole = True
            return
        if "." in cls.__qualname__ or "<locals>" in cls.__qualname__:
            whole = True
            return
        method = getattr(item, "_testMethodName", "")
        if not method or not hasattr(cls, method):
            whole = True
            return
        has_class_fixture = (
            cls.setUpClass.__func__ is not unittest.TestCase.setUpClass.__func__
            or cls.tearDownClass.__func__ is not unittest.TestCase.tearDownClass.__func__
        )
        key = f"{mod_name}.{cls.__qualname__}"
        entry = classes.setdefault(key, {"module": mod_name, "has_class_fixture": has_class_fixture, "tests": []})
        entry["tests"].append(f"{key}.{method}")

    walk(suite)
    return whole, classes

if has_subdirs:
    suite = unittest.defaultTestLoader.discover(str(directory))
    whole, classes = inspect_suite(suite)
    print(json.dumps({"fallback_directory": whole, "discover_files": [], "classes": {} if whole else classes}))
else:
    discover_files = []
    all_classes = {}
    for path in sorted(directory.glob("test*.py")):
        suite = unittest.defaultTestLoader.discover(str(directory), pattern=path.name)
        whole, classes = inspect_suite(suite, expected_module=path.stem)
        if whole:
            discover_files.append(path.name)
        else:
            all_classes.update(classes)
    print(json.dumps({"fallback_directory": False, "discover_files": discover_files, "classes": all_classes}))
"""


class WorkUnit:
    __slots__ = ("label", "cwd", "command", "priority", "weight")

    def __init__(self, label: str, cwd: Path, command: list[str], priority: int, weight: int) -> None:
        self.label = label
        self.cwd = cwd
        self.command = command
        self.priority = priority
        self.weight = weight


def commands(root: Path) -> list[tuple[Path, list[str]]]:
    groups = []
    # Explicit files retain hyphenated names and assertion-based __main__ suites.
    for path in sorted(set(root.glob("Tools/test-*.py")) | set(root.glob("Tools/test_*.py"))):
        groups.append((root, [sys.executable, str(path)]))
    # Separate discovery processes preserve imports and each suite's local cwd.
    for directory in sorted(root.glob("Github/*/tests")) + [root / "Tools/ci/tests"]:
        if not directory.is_dir():
            raise ValueError(f"Missing Python test group: {directory}")
        groups.append((directory, [sys.executable, "-m", "unittest", "discover", "-s", str(directory), "-v"]))
    if not groups:
        raise ValueError("No Python test groups were found")
    return groups


def _base_environment() -> dict[str, str]:
    environment = os.environ.copy()
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    # Extracted scripts that invoke python3 must use the selected interpreter too.
    environment["PATH"] = str(Path(sys.executable).parent) + os.pathsep + environment.get("PATH", "")
    # Avoid multi-second .NET CLI telemetry flushes under GITHUB_ACTIONS=true and PowerShell update checks.
    environment.setdefault("DOTNET_CLI_TELEMETRY_OPTOUT", "1")
    environment.setdefault("DOTNET_NOLOGO", "1")
    environment.setdefault("DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE", "1")
    environment.setdefault("POWERSHELL_TELEMETRY_OPTOUT", "1")
    environment.setdefault("POWERSHELL_UPDATECHECK", "Off")
    return environment


def _resolve_workers(max_workers: int | None, sequential: bool) -> int:
    if sequential or os.environ.get(SEQUENTIAL_ENV, "").strip().lower() in {"1", "true", "yes"}:
        return 1
    if max_workers is None:
        raw = os.environ.get(MAX_WORKERS_ENV, "").strip()
        if raw:
            try:
                max_workers = int(raw)
            except ValueError as error:
                raise ValueError(f"Invalid {MAX_WORKERS_ENV}: {raw}") from error
        else:
            max_workers = min(os.cpu_count() or 1, DEFAULT_MAX_WORKERS)
    if max_workers < 1:
        raise ValueError(f"max_workers must be at least 1, got {max_workers}")
    return max_workers


def _is_discover_group(command: list[str]) -> bool:
    return len(command) >= 4 and command[1:4] == ["-m", "unittest", "discover"]


def _discover_units(root: Path, directory: Path, fallback_command: list[str], environment: dict[str, str],
                    workers: int) -> list[WorkUnit]:
    rel_dir = directory.relative_to(root).as_posix() or "."
    probe = subprocess.run(
        [sys.executable, "-c", _DISCOVER_SCRIPT, str(directory)],
        cwd=directory,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        return [WorkUnit(rel_dir, directory, fallback_command, priority=1, weight=100)]
    try:
        payload = json.loads(probe.stdout)
    except ValueError:
        return [WorkUnit(rel_dir, directory, fallback_command, priority=1, weight=100)]

    if payload.get("fallback_directory"):
        return [WorkUnit(rel_dir, directory, fallback_command, priority=1, weight=100)]

    units: list[WorkUnit] = []
    for filename in payload.get("discover_files", []):
        units.append(WorkUnit(
            f"{rel_dir} :: {filename}",
            directory,
            [sys.executable, "-m", "unittest", "discover", "-s", str(directory), "-p", filename, "-v"],
            priority=1,
            weight=50,
        ))

    stateless_by_module: dict[str, list[str]] = {}
    for class_key, entry in sorted(payload.get("classes", {}).items()):
        tests = entry["tests"]
        if not tests:
            continue
        module_path = directory / f"{entry['module']}.py"
        file_bytes = module_path.stat().st_size if module_path.is_file() else 0
        if entry["has_class_fixture"]:
            units.append(WorkUnit(
                f"{rel_dir} :: {class_key}",
                directory,
                [sys.executable, "-m", "unittest", "-v", class_key],
                priority=0,
                weight=max(file_bytes, len(tests) * 1000),
            ))
        else:
            stateless_by_module.setdefault(entry["module"], []).extend(tests)

    for module_name, tests in sorted(stateless_by_module.items()):
        module_path = directory / f"{module_name}.py"
        file_bytes = module_path.stat().st_size if module_path.is_file() else 0
        if len(tests) > SHARD_SIZE:
            shard_count = min(workers, math.ceil(len(tests) / SHARD_SIZE))
            for index in range(shard_count):
                shard = tests[index::shard_count]
                if not shard:
                    continue
                units.append(WorkUnit(
                    f"{rel_dir} :: {module_name} [{index + 1}/{shard_count}]",
                    directory,
                    [sys.executable, "-m", "unittest", "-v", *shard],
                    priority=1,
                    weight=file_bytes,
                ))
        else:
            units.append(WorkUnit(
                f"{rel_dir} :: {module_name}",
                directory,
                [sys.executable, "-m", "unittest", "-v", *tests],
                priority=1,
                weight=file_bytes,
            ))

    if not units:
        return [WorkUnit(rel_dir, directory, fallback_command, priority=3, weight=0)]
    return units


def _plan_units(root: Path, groups: list[tuple[Path, list[str]]], environment: dict[str, str],
                workers: int) -> list[WorkUnit]:
    units: list[WorkUnit] = []
    discover_groups: list[tuple[Path, list[str]]] = []
    for directory, command in groups:
        if _is_discover_group(command):
            discover_groups.append((directory, command))
        else:
            script_path = Path(command[1])
            label = script_path.relative_to(root).as_posix()
            file_bytes = script_path.stat().st_size if script_path.is_file() else 0
            units.append(WorkUnit(label, directory, command, priority=0, weight=file_bytes))

    if discover_groups:
        probe_workers = min(workers, len(discover_groups))
        with ThreadPoolExecutor(max_workers=probe_workers) as pool:
            futures = [
                pool.submit(_discover_units, root, directory, command, environment, workers)
                for directory, command in discover_groups
            ]
            for future in futures:
                units.extend(future.result())

    units.sort(key=lambda unit: (unit.priority, -unit.weight, unit.label))
    return units


def run(root: Path, *, max_workers: int | None = None, sequential: bool = False, verbose: bool = False) -> int:
    if sys.version_info < (3, 12):
        raise ValueError("Python 3.12 or later is required")
    environment = _base_environment()
    groups = commands(root)
    workers = _resolve_workers(max_workers, sequential)
    started = time.perf_counter()

    if workers == 1:
        failures = []
        print(f"Python suite: {sys.executable} ({sys.version.split()[0]}), {len(groups)} groups (sequential)", flush=True)
        for directory, command in groups:
            print(f"\nRunning {command[-1]} in {directory.relative_to(root) or '.'}", flush=True)
            result = subprocess.run(command, cwd=directory, env=environment, check=False)
            if result.returncode:
                failures.append((command, result.returncode))
        for command, code in failures:
            print(f"FAILED ({code}): {' '.join(command)}", file=sys.stderr)
        elapsed = time.perf_counter() - started
        print(f"Python suite: {len(groups) - len(failures)}/{len(groups)} groups passed in {elapsed:.2f}s", flush=True)
        return 1 if failures else 0

    units = _plan_units(root, groups, environment, workers)
    effective_workers = min(workers, len(units))
    print(
        f"Python suite: {sys.executable} ({sys.version.split()[0]}), "
        f"{len(groups)} groups -> {len(units)} units (workers={effective_workers})",
        flush=True,
    )

    failures: list[tuple[list[str], int]] = []
    timings: list[tuple[float, str]] = []
    output_lock = threading.Lock()
    completed = 0

    def execute(unit: WorkUnit) -> tuple[WorkUnit, int, float, str]:
        unit_start = time.perf_counter()
        result = subprocess.run(
            unit.command,
            cwd=unit.cwd,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )
        return unit, result.returncode, time.perf_counter() - unit_start, result.stdout

    with ThreadPoolExecutor(max_workers=effective_workers) as pool:
        future_map = {pool.submit(execute, unit): unit for unit in units}
        for future in as_completed(future_map):
            unit, returncode, duration, combined_output = future.result()
            with output_lock:
                completed += 1
                timings.append((duration, unit.label))
                status = "PASS" if returncode == 0 else f"FAIL ({returncode})"
                print(f"[{completed:3d}/{len(units):3d}] {status:9s} {duration:6.2f}s  {unit.label}", flush=True)
                if returncode != 0 or verbose:
                    if combined_output:
                        print(combined_output, end="" if combined_output.endswith("\n") else "\n", flush=True)
                if returncode != 0:
                    failures.append((unit.command, returncode))

    for command, code in failures:
        print(f"FAILED ({code}): {' '.join(command)}", file=sys.stderr)

    elapsed = time.perf_counter() - started
    slowest = ", ".join(f"{label} ({duration:.1f}s)" for duration, label in sorted(timings, reverse=True)[:5])
    print(
        f"Python suite: {len(units) - len(failures)}/{len(units)} units passed in {elapsed:.2f}s "
        f"(workers={effective_workers})",
        flush=True,
    )
    if slowest:
        print(f"Slowest units: {slowest}", flush=True)
    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-workers", type=int, default=None, help="Maximum concurrent test subprocesses")
    parser.add_argument("--sequential", action="store_true", help="Run each group sequentially without sharding")
    parser.add_argument("--verbose", action="store_true", help="Print output from passing parallel units too")
    args = parser.parse_args()
    try:
        return run(ROOT, max_workers=args.max_workers, sequential=args.sequential, verbose=args.verbose)
    except (OSError, ValueError) as error:
        print(f"Python suite failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
