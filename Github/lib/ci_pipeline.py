#!/usr/bin/env python3
"""Shared, stdlib-only CI test/build stages, importable by the local check.

Workflow-owned composites provide this file and the NuGet configuration. The
module's Builds gitlink supplies product imports only, never executable CI code.
All commands run with the module as cwd so its global.json controls the SDK.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from typing import Any

# -I excludes the script directory. Only this workflow-owned directory is added.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_config import BUILDS_REPOSITORY, ConfigError, PROFILE_NAME, _read_json, load_config, validate_config
import ci_reports


NUGET_CONFIG = Path(__file__).resolve().parents[2] / "NuGet.ci.Config"
OWNER_HELPER = Path(__file__).resolve().parents[1] / "run-module-integration" / "run_module_integration.py"
PROPERTIES = ("IsTestProject", "TargetFramework", "TargetFrameworks", "IsCrossTargetingBuild", "XunitTestProject", "TargetPath")
DEFAULT_TEST_PROJECT_TIMEOUT_SECONDS = 900.0
README_TFM = "net11.0"
SDK_VERSION = re.compile(r"11\.0\.[0-9]{3}")
TEST_PROJECT_TIMEOUT_ENV = "HEXALITH_CI_TEST_PROJECT_TIMEOUT_SECONDS"
_SUBREAPER_LOCK = threading.Lock()
_SUBREAPER_COUNT = 0
_SUBREAPER_PREVIOUS: int | None = None
_ACTIVE_DIRECT_PIDS: set[int] = set()
_OUTPUT_LOCK = threading.Lock()
_XUNIT_CONFIG_LOCK = threading.Lock()


def _evaluation_workers(count: int) -> int:
    """Bound concurrent MSBuild evaluations without oversubscribing."""
    return max(1, min(count, os.cpu_count() or 4, 16))


class _EvaluationCache:
    """Thread-safe per-run cache of evaluated MSBuild project properties."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[tuple[Any, ...], dict[str, str]] = {}

    def get(self, root: Path, project: str, *, framework: str = "",
            properties: tuple[str, ...] = PROPERTIES,
            flags: list[str] | None = None,
            targets: tuple[str, ...] = ()) -> dict[str, str]:
        key = (root.resolve(), project, framework, properties,
               tuple(flags) if flags is not None else None, targets)
        with self._lock:
            cached = self._values.get(key)
        if cached is not None:
            return cached
        kwargs: dict[str, Any] = {}
        if framework:
            kwargs["framework"] = framework
        if properties != PROPERTIES:
            kwargs["properties"] = properties
        if flags is not None:
            kwargs["flags"] = flags
        if targets:
            kwargs["targets"] = targets
        value = evaluated_properties(root, project, **kwargs)
        with self._lock:
            return self._values.setdefault(key, value)


class PipelineError(ConfigError):
    """Discovery or preparation failed closed, or a product command failed."""

    def __init__(self, message: str, returncode: int = 1):
        super().__init__(message)
        self.returncode = returncode if returncode > 0 else 128 - returncode


class CommandTimeoutError(PipelineError):
    """A bounded product command exceeded its timeout and its process tree was reaped."""


@dataclass(frozen=True)
class PreparedConfig:
    """Validated module context, independent of GitHub Actions."""

    workspace: Path
    root: Path
    document: dict[str, Any]
    solution: str
    global_json: str
    submodules: tuple[str, ...]


@dataclass(frozen=True)
class TestProjects:
    """Ordinal repository-relative project paths for each disposition."""

    unit: tuple[str, ...]
    integration: tuple[str, ...]
    excluded: tuple[str, ...]


@dataclass(frozen=True)
class RunnerOwnedProfile:
    """One standalone runner-owned package profile and any attached profiles bound to its live owner."""

    project: str
    profile: str
    attached: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class RunnerOwnedPlan:
    """Ordered runner-owned integration plan covering all declared native package profiles."""

    owners: tuple[RunnerOwnedProfile, ...]
    projects: frozenset[str]
    multi_profile: bool


def build_flags(nuget_config: Path = NUGET_CONFIG) -> list[str]:
    """Return mandatory flags shared by restore, build, evaluation and tests."""
    return ["-noAutoResponse", "-p:Configuration=Release", "-warnaserror",
            "-p:UseHexalithProjectReferences=false", "-p:ShouldUnsetParentConfigurationAndPlatform=false",
            "-p:NuGetAudit=true", "-p:NuGetAuditMode=all", "-p:NuGetAuditLevel=low",
            f"-p:RestoreConfigFile={nuget_config.resolve()}",
            "-p:EnableNETAnalyzers=true", "-p:RunAnalyzers=true",
            "-p:RunAnalyzersDuringBuild=true"]


def test_flags(runner: str) -> list[str]:
    """Adapt engine switches to MTP's in-process MSBuild evaluation.

    MTP forwards unknown switches to test applications: -noAutoResponse and
    -warnaserror cause an invalid-option handshake failure. Its in-process
    MSBuild API does not parse automatic response files. Keep all properties,
    and express warnings-as-errors as properties in this one command path.
    """
    flags = build_flags()
    if runner == "Microsoft.Testing.Platform":
        flags = [flag for flag in flags if flag not in ("-noAutoResponse", "-warnaserror")]
        flags.extend(("-p:TreatWarningsAsErrors=true", "-p:MSBuildTreatWarningsAsErrors=true"))
    return flags


def _positive_timeout(value: Any, label: str) -> float:
    """Validate that a timeout or budget input is a positive finite number."""
    if (not isinstance(value, (int, float)) or isinstance(value, bool)
            or not math.isfinite(value) or value <= 0):
        raise PipelineError(f"{label} must be a positive finite number: {value!r}")
    return float(value)


def _format_timeout(seconds: float) -> str:
    """Format a timeout duration cleanly for diagnostics."""
    rounded = round(seconds, 3)
    return f"{seconds:g}s" if rounded <= 0 else f"{rounded:g}s"


def _teardown_reserve_seconds(budget_seconds: float) -> float:
    """Reserve a small teardown margin from a configured job budget."""
    return min(120.0, budget_seconds * 0.05)


def _job_budget_seconds(job_timeout_minutes: int | float | None = None) -> float | None:
    """Resolve the configured job timeout budget in seconds, or None if unbounded."""
    raw_minutes = os.environ.get("CI_JOB_TIMEOUT_MINUTES", "").strip()
    if raw_minutes:
        try:
            parsed = float(raw_minutes)
        except ValueError as error:
            raise PipelineError(f"CI_JOB_TIMEOUT_MINUTES must be a positive finite number: {raw_minutes!r}") from error
        minutes = _positive_timeout(parsed, "CI_JOB_TIMEOUT_MINUTES")
    elif job_timeout_minutes is not None:
        minutes = _positive_timeout(job_timeout_minutes, "job timeout minutes")
    else:
        return None
    return minutes * 60.0


def test_project_timeout_seconds(budget_seconds: float | None = None) -> float:
    """Return the per-project test timeout cap in seconds."""
    raw = os.environ.get(TEST_PROJECT_TIMEOUT_ENV, "").strip()
    if not raw:
        if budget_seconds is not None:
            return budget_seconds - _teardown_reserve_seconds(budget_seconds)
        return DEFAULT_TEST_PROJECT_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError as error:
        raise PipelineError(f"{TEST_PROJECT_TIMEOUT_ENV} must be a positive finite number: {raw!r}") from error
    return _positive_timeout(value, TEST_PROJECT_TIMEOUT_ENV)


def _job_budget_deadline(job_timeout_minutes: int | float | None = None, *,
                         budget_seconds: float | None = None) -> float | None:
    """Return a monotonic deadline for the remaining usable job budget, or None if unbounded."""
    if budget_seconds is None:
        budget_seconds = _job_budget_seconds(job_timeout_minutes)
    if budget_seconds is None:
        return None
    usable_budget = budget_seconds - _teardown_reserve_seconds(budget_seconds)
    raw_started = os.environ.get("CI_JOB_STARTED_EPOCH", "").strip()
    if raw_started:
        try:
            started = float(raw_started)
        except ValueError as error:
            raise PipelineError(f"CI_JOB_STARTED_EPOCH must be a positive finite number: {raw_started!r}") from error
        started = _positive_timeout(started, "CI_JOB_STARTED_EPOCH")
        elapsed = max(0.0, time.time() - started)
        return time.monotonic() + (usable_budget - elapsed)
    return time.monotonic() + usable_budget


def _process_state(pid: int) -> str | None:
    """Return the one-character /proc state, or None when the process is already gone."""
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as handle:
            stat = handle.read()
    except OSError:
        return None
    marker = stat.rfind(")")
    if marker < 0 or marker + 2 >= len(stat):
        return None
    fields = stat[marker + 2:].split()
    return fields[0] if fields else None


def _acquire_subreaper(libc) -> None:
    """Reference-count Linux subreaper ownership across concurrent bounded commands."""
    global _SUBREAPER_COUNT, _SUBREAPER_PREVIOUS
    with _SUBREAPER_LOCK:
        if _SUBREAPER_COUNT == 0:
            previous = ctypes.c_int()
            if (libc.prctl(37, ctypes.byref(previous), 0, 0, 0) != 0
                    or libc.prctl(36, 1, 0, 0, 0) != 0):
                raise OSError(ctypes.get_errno(), "cannot contain the command's forwarded children")
            _SUBREAPER_PREVIOUS = previous.value
        _SUBREAPER_COUNT += 1


def _release_subreaper(libc) -> int:
    """Restore previous Linux subreaper state once the last bounded command finishes."""
    global _SUBREAPER_COUNT, _SUBREAPER_PREVIOUS
    with _SUBREAPER_LOCK:
        if _SUBREAPER_COUNT <= 0:
            return 0
        _SUBREAPER_COUNT -= 1
        if _SUBREAPER_COUNT == 0 and _SUBREAPER_PREVIOUS is not None:
            previous = _SUBREAPER_PREVIOUS
            _SUBREAPER_PREVIOUS = None
            return libc.prctl(36, previous, 0, 0, 0)
        return 0


def _reap_adopted_zombies(direct_pid: int) -> None:
    """Collect exited adopted children so callers can observe that a kill finished.

    The direct command is left for ``Popen.communicate``. A subreaper keeps every
    other exited descendant as a zombie until this process waits for it, and .NET
    ``HasExited`` stays false while that ``/proc`` entry exists.
    """
    if not sys.platform.startswith("linux"):
        return
    task_root = f"/proc/{os.getpid()}/task"
    try:
        threads = os.listdir(task_root)
    except OSError:
        return
    with _SUBREAPER_LOCK:
        protected = _ACTIVE_DIRECT_PIDS | {direct_pid}
    seen: set[int] = set()
    for tid in threads:
        try:
            with open(f"{task_root}/{tid}/children", encoding="ascii", errors="replace") as handle:
                children = handle.read().split()
        except OSError:
            continue
        for text in children:
            if not text.isdigit():
                continue
            pid = int(text)
            if pid in protected or pid in seen:
                continue
            seen.add(pid)
            if _process_state(pid) != "Z":
                continue
            with _SUBREAPER_LOCK:
                if pid in _ACTIVE_DIRECT_PIDS:
                    continue
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass


def _reap_adopted_zombies_until(direct_pid: int, stop: threading.Event) -> None:
    """Reap adopted zombies until bounded-command cleanup begins."""
    while not stop.is_set():
        _reap_adopted_zombies(direct_pid)
        stop.wait(0.05)
    _reap_adopted_zombies(direct_pid)


def _stop_command_tree(process: subprocess.Popen) -> None:
    """Stop the private process group/tree and reap adopted descendants."""
    if os.name == "nt":
        if process.poll() is None:
            try:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            except OSError:
                try:
                    process.kill()
                except OSError:
                    pass
        process.wait()
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        process.wait()
        return
    deadline = time.monotonic() + 0.5
    while True:
        if process.poll() is not None:
            while True:
                try:
                    child, _status = os.waitpid(-process.pid, os.WNOHANG)
                except ChildProcessError:
                    break
                if child == 0:
                    break
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            process.wait()
            return
        if time.monotonic() >= deadline:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(0.01)


def run_command(arguments: list[str], root: Path, *, capture: bool = False,
                timeout: float | None = None) -> str:
    """Execute without a shell and preserve a failing product's exit status."""
    environment = os.environ.copy()
    environment.update(DOTNET_CLI_UI_LANGUAGE="en-US", DOTNET_NOLOGO="1")
    if timeout is None:
        try:
            result = subprocess.run(arguments, cwd=root, env=environment, text=True,
                                    stdout=subprocess.PIPE if capture else None,
                                    stderr=subprocess.PIPE if capture else None, check=False)
        except OSError as error:
            raise PipelineError(f"cannot execute {arguments[0]}: {error}") from error
        if result.returncode:
            if capture:
                print(result.stdout, end="", file=sys.stderr)
                print(result.stderr, end="", file=sys.stderr)
            raise PipelineError(f"{shlex.join(arguments)} failed ({result.returncode})", result.returncode)
        return result.stdout if capture else ""

    bounded_timeout = _positive_timeout(timeout, "command timeout")
    libc = None
    subreaper_acquired = False
    if sys.platform.startswith("linux"):
        # Linux subreaping lets us wait for adopted grandchildren after their
        # immediate parent exits; process-group signals alone leave orphan zombies.
        # Those adopted exits are reaped while the command runs, so a killed
        # orphan does not remain a zombie until this process itself exits.
        libc = ctypes.CDLL(None, use_errno=True)
        _acquire_subreaper(libc)
        subreaper_acquired = True

    process = None
    reaper: threading.Thread | None = None
    reaper_stop: threading.Event | None = None
    stdout, stderr = "", ""
    timeout_error: subprocess.TimeoutExpired | None = None
    popen_kwargs: dict[str, Any] = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                                    if os.name == "nt" else {"start_new_session": True})
    try:
        try:
            with _SUBREAPER_LOCK:
                process = subprocess.Popen(arguments, cwd=root, env=environment, text=True,
                                           stdout=subprocess.PIPE if capture else None,
                                           stderr=subprocess.PIPE if capture else None,
                                           **popen_kwargs)
                _ACTIVE_DIRECT_PIDS.add(process.pid)
        except OSError as error:
            raise PipelineError(f"cannot execute {arguments[0]}: {error}") from error
        if libc is not None:
            reaper_stop = threading.Event()
            reaper = threading.Thread(
                target=_reap_adopted_zombies_until,
                args=(process.pid, reaper_stop),
                name="hexalith-ci-reaper",
                daemon=True)
            reaper.start()
        try:
            stdout, stderr = process.communicate(timeout=bounded_timeout)
        except subprocess.TimeoutExpired as error:
            timeout_error = error
    finally:
        # A second cancellation must not interrupt tree cleanup or restore the
        # subreaper state before all owned descendants have been observed gone.
        mask = None
        if hasattr(signal, "pthread_sigmask"):
            mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT, signal.SIGHUP})
        try:
            if reaper_stop is not None:
                reaper_stop.set()
            if reaper is not None:
                reaper.join()
            if process is not None:
                _stop_command_tree(process)
                with _SUBREAPER_LOCK:
                    _ACTIVE_DIRECT_PIDS.discard(process.pid)
                _reap_adopted_zombies(process.pid)
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        stream.close()
        finally:
            restored = 0
            if libc is not None and subreaper_acquired:
                restored = _release_subreaper(libc)
            if mask is not None:
                signal.pthread_sigmask(signal.SIG_SETMASK, mask)
            if restored != 0:
                raise OSError(ctypes.get_errno(), "cannot restore command containment state")

    if timeout_error is not None:
        if capture:
            chunks = []
            for chunk in (timeout_error.stdout, timeout_error.stderr):
                if chunk:
                    chunks.append(chunk.decode("utf-8", errors="replace") if isinstance(chunk, bytes) else chunk)
            if chunks:
                with _OUTPUT_LOCK:
                    print("".join(chunks), end="", file=sys.stderr, flush=True)
        raise CommandTimeoutError(
            f"{shlex.join(arguments)} timed out after {_format_timeout(bounded_timeout)}"
        ) from timeout_error
    if process.returncode:
        if capture:
            with _OUTPUT_LOCK:
                print(stdout + stderr, end="", file=sys.stderr, flush=True)
        raise PipelineError(f"{shlex.join(arguments)} failed ({process.returncode})", process.returncode)
    return stdout if capture else ""


def contained_path(root: Path, value: str, *, kind: str) -> Path:
    """Resolve an existing module-owned path without escaping through symlinks."""
    if (not value or value.startswith("/") or "\\" in value or "${{" in value
            or re.match(r"[A-Za-z]:", value) or any(part in ("", ".", "..") for part in value.split("/"))
            or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in value)):
        raise PipelineError(f"unsafe {kind} path: {value!r}")
    resolved = (root / value).resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise PipelineError(f"{kind} escapes its repository: {value!r}")
    return resolved


def prepare_config(workspace: Path, *, repository: str, module_root: str = "",
                   expected_source: str = "") -> PreparedConfig:
    """Load the strict configuration before any SDK or product command runs."""
    workspace = workspace.resolve()
    if (module_root or expected_source) and repository != BUILDS_REPOSITORY:
        raise PipelineError("module-root and expected-source are test-only Builds inputs")
    if expected_source and not module_root:
        raise PipelineError("expected-source requires module-root")
    root = contained_path(workspace, module_root, kind="module-root") if module_root else workspace
    if not root.is_dir():
        raise PipelineError(f"module root does not exist: {root}")
    if expected_source:
        source = contained_path(workspace, expected_source, kind="expected-source")
        if not source.is_dir():
            raise PipelineError(f"expected-source does not exist: {source}")
    config = load_config(root / ".github/hexalith-ci.json", repository=repository, module_root=module_root)
    if config["solution"] == "none":
        return PreparedConfig(workspace, root, config, "none", "", ())
    solution = contained_path(root, config["solution"], kind="solution")
    if not solution.is_file():
        raise PipelineError(f"solution does not exist: {solution}")
    if config.get("moduleManifest"):
        manifest = contained_path(root, config["moduleManifest"], kind="module manifest")
        if not manifest.is_file():
            raise PipelineError(f"module manifest does not exist: {manifest}")
        candidate = root
        for part in config["moduleManifest"].split("/"):
            candidate = candidate / part
            if candidate.is_symlink() or getattr(candidate.lstat(), "st_file_attributes", 0) & 1024:
                raise PipelineError("module manifest traverses a symbolic link or reparse point")
        _read_json(manifest)
    if config.get("publishedBuilds"):
        binding_path = contained_path(root, config["publishedBuilds"], kind="published Builds binding")
        from module_preparation import _real
        _real(root / config["publishedBuilds"])
        import published_builds
        published_builds.validate_binding(_read_json(binding_path))
    global_json = root / "global.json"
    sdk = _read_json(global_json)
    if (not isinstance(sdk, dict) or not isinstance(sdk.get("sdk"), dict)
            or not isinstance(sdk["sdk"].get("version"), str) or not sdk["sdk"]["version"]):
        raise PipelineError(f"{global_json}: sdk.version is required")
    if not SDK_VERSION.fullmatch(sdk["sdk"]["version"]):
        raise PipelineError(f"{global_json}: modules require a .NET 11 SDK (11.0.x)")
    test_runner(root)  # Reject malformed runner metadata before setup-dotnet.
    prefix = f"{module_root}/" if module_root else ""
    # In Builds' own repository, including a module-root fixture, the workspace
    # is the Builds tree under test; it never has a Builds gitlink to initialize.
    paths = [] if repository == BUILDS_REPOSITORY else ["references/Hexalith.Builds"]
    paths.extend(config["submodules"])
    submodules = tuple(dict.fromkeys(prefix + path for path in paths))
    return PreparedConfig(workspace, root, config, prefix + config["solution"],
                          prefix + "global.json", submodules)


def check_documentation(prepared: PreparedConfig, repository: str, *, summary: Path | None = None) -> None:
    from docs_check import OWN_CI, check
    own_ci = repository.casefold() in OWN_CI and prepared.workspace == prepared.root
    managed = None if own_ci else prepared.document
    if managed is not None and managed.get("docs", "off") == "off":
        return
    try:
        passed = check(prepared.root, repository, managed=managed, summary=summary)
    except (ValueError, OSError) as exc:
        raise PipelineError(f"Invalid documentation settings: {exc}") from exc
    if not passed:
        raise PipelineError("README checks failed; fix the reported findings")


def initialize_submodules(prepared: PreparedConfig) -> None:
    """Initialize only explicit gitlinks declared in the checkout's root file."""
    if not prepared.submodules:
        return
    # NUL-separated records keep submodule names containing spaces apart from paths.
    text = run_command(["git", "config", "-z", "--file", ".gitmodules", "--get-regexp",
                        r"^submodule\..*\.path$"], prepared.workspace, capture=True)
    declared = [record.partition("\n")[2] for record in text.split("\0") if record]
    if len(set(declared)) != len(declared):
        raise PipelineError("duplicate paths in root .gitmodules")
    for path in prepared.submodules:
        contained_path(prepared.workspace, path, kind="submodule")
        if path not in declared:
            raise PipelineError(f"submodule is not declared in root .gitmodules: {path}")
        entries = [entry for entry in run_command(
            ["git", "--literal-pathspecs", "ls-files", "-z", "--stage", "--", path],
            prepared.workspace, capture=True).split("\0") if entry]
        # A directory pathspec also matches gitlinks below it; require the exact path.
        if (len(entries) != 1 or not entries[0].startswith("160000 ")
                or entries[0].partition("\t")[2] != path):
            raise PipelineError(f"declared submodule is not a direct root gitlink: {path}")
    run_command(["git", "--literal-pathspecs", "-c", "protocol.file.allow=never", "-c", "submodule.recurse=false",
                 "submodule", "update", "--init", "--checkout", "--jobs=4", "--",
                 *prepared.submodules], prepared.workspace)


def test_runner(root: Path) -> str:
    """Use the SDK's global.json runner selection, with ordinary VSTest default."""
    document = _read_json(root / "global.json")
    if not isinstance(document, dict):
        raise PipelineError("global.json must contain an object")
    metadata = document.get("test", {})
    if not isinstance(metadata, dict):
        raise PipelineError("global.json test must contain an object")
    runner = metadata.get("runner", "VSTest")
    if runner not in ("VSTest", "Microsoft.Testing.Platform"):
        raise PipelineError(f"unsupported global.json test runner: {runner!r}")
    return runner


def solution_projects(root: Path, solution: str) -> tuple[str, ...]:
    """Ask the selected SDK for solution membership; never search source files."""
    solution_path = contained_path(root, solution, kind="solution")
    text = run_command(["dotnet", "sln", str(solution_path), "list"], root, capture=True)
    lines = text.strip().splitlines()
    if lines == ["No projects found in the solution."]:
        return ()
    if len(lines) < 2 or lines[0].strip() != "Project(s)" or set(lines[1].strip()) != {"-"}:
        raise PipelineError("unsupported dotnet sln list output; project discovery failed")
    projects = []
    for line in lines[2:]:
        path = line.strip().replace("\\", "/")
        # SDK paths are relative to the solution directory, not the module root.
        project = (solution_path.parent / path).resolve()
        if not project.is_relative_to(root.resolve()) or not project.is_file() or project.suffix != ".csproj":
            raise PipelineError(f"unsupported or missing solution project: {path!r}")
        projects.append(project.relative_to(root.resolve()).as_posix())
    if len(projects) != len(set(projects)):
        raise PipelineError("duplicate project in solution discovery")
    return tuple(sorted(projects))


def target_frameworks(properties: dict[str, str]) -> list[str]:
    """Split evaluated TargetFrameworks like the SDK: trim entries, drop empty ones."""
    return [framework.strip() for framework in properties["TargetFrameworks"].split(";") if framework.strip()]


def evaluated_properties(root: Path, project: str, *, framework: str = "",
                         properties: tuple[str, ...] = PROPERTIES,
                         flags: list[str] | None = None,
                         targets: tuple[str, ...] = ()) -> dict[str, str]:
    """Read real MSBuild evaluation in the same package-mode Release context."""
    sdk_project = project if flags is None else str(contained_path(root, project, kind="project"))
    arguments = ["dotnet", "msbuild", sdk_project, "-nologo", "-verbosity:quiet",
                 "-getProperty:" + ",".join(properties), *(build_flags() if flags is None else flags)]
    if framework:
        arguments.append(f"-p:TargetFramework={framework}")
    if targets:
        arguments.append("-target:" + ";".join(targets))
    output = run_command(arguments, root, capture=True)
    try:
        # MSBuild emits a plain value for one -getProperty name, even for
        # values such as true, numbers or an empty string that resemble JSON.
        values = ({properties[0]: output.rstrip("\r\n")} if len(properties) == 1
                  else json.loads(output)["Properties"])
        if not isinstance(values, dict) or any(not isinstance(values.get(key), str) for key in properties):
            raise ValueError("missing or non-string properties")
        for name in ("IsTestProject", "XunitTestProject"):
            if name in values and values[name].lower() not in ("", "true", "false"):
                raise ValueError(f"{name} must be true, false or empty")
        return values
    except (ValueError, KeyError, TypeError) as error:
        raise PipelineError(f"{project}: invalid MSBuild discovery metadata: {error}") from error


def _eval_project(root: Path, project: str, *, framework: str = "",
                  eval_cache: _EvaluationCache | None = None) -> dict[str, str]:
    if eval_cache is not None:
        return eval_cache.get(root, project, framework=framework)
    return evaluated_properties(root, project, framework=framework) if framework else evaluated_properties(root, project)


def discover_test_projects(root: Path, solution: str, additional: tuple[str, ...] = (), *,
                           eval_cache: _EvaluationCache | None = None) -> tuple[str, ...]:
    """Evaluate every solution project, including each cross-targeting inner build."""
    members = solution_projects(root, solution)
    for project in additional:
        if not contained_path(root, project, kind="additional test project").is_file():
            raise PipelineError(f"additional test project does not exist: {project}")
    candidates = sorted(set(members) | set(additional))
    additional_set = set(additional)

    def inspect_project(project: str) -> tuple[str, bool]:
        outer = _eval_project(root, project, eval_cache=eval_cache)
        frameworks = target_frameworks(outer)
        if outer["IsCrossTargetingBuild"].lower() not in ("", "true", "false"):
            raise PipelineError(f"{project}: invalid IsCrossTargetingBuild")
        if outer["IsCrossTargetingBuild"].lower() == "true" and not frameworks:
            raise PipelineError(f"{project}: cross-targeting build has no TargetFrameworks")
        values = [_eval_project(root, project, framework=framework, eval_cache=eval_cache)
                  for framework in frameworks]
        flags = [value["IsTestProject"].lower() == "true" for value in values]
        if flags and len(set(flags)) != 1:
            raise PipelineError(f"{project}: IsTestProject differs across target frameworks")
        is_test = flags[0] if flags else outer["IsTestProject"].lower() == "true"
        if flags and outer["IsTestProject"] and (outer["IsTestProject"].lower() == "true") != is_test:
            raise PipelineError(f"{project}: outer and inner IsTestProject disagree")
        if not is_test and project in additional_set:
            raise PipelineError(f"additional project is not an evaluated test project: {project}")
        return project, is_test

    if len(candidates) > 1:
        with ThreadPoolExecutor(max_workers=_evaluation_workers(len(candidates))) as pool:
            futures = [pool.submit(inspect_project, project) for project in candidates]
            evaluated = [future.result() for future in futures]
    else:
        evaluated = [inspect_project(project) for project in candidates]
    return tuple(project for project, is_test in evaluated if is_test)


def classify_projects(projects: tuple[str, ...], document: dict[str, Any], *,
                      repository: str, module_root: str = "") -> TestProjects:
    """Apply AD-13 names and only integration/enabled-action exclusions."""
    validate_config(document, repository=repository, module_root=module_root)
    known = set(projects)
    overrides = (set(document["tests"]["integration"]) | document["tests"]["exclude"].keys()
                 | document["tests"]["minimumExpectedTests"].keys())
    overrides |= set(document["tests"].get("reports", {}).get("coverage", {}).get("projects", []))
    if overrides - known:
        raise PipelineError("test overrides name unknown test projects: " + ", ".join(sorted(overrides - known)))
    unit, integration, excluded = [], [], []
    for project in sorted(known):
        name = Path(project).stem
        if project in document["tests"]["exclude"]:
            excluded.append(project)
        elif (project in document["tests"]["integration"] or "E2E" in name
              or name.endswith(("IntegrationTests", "Integration.Tests", "AppHost.Tests"))):
            integration.append(project)
        else:
            unit.append(project)
    return TestProjects(tuple(unit), tuple(integration), tuple(excluded))


def restore_and_build(prepared: PreparedConfig, *, publish_native_build: bool = False) -> None:
    """Restore once, then build Release with analyzers and mandatory settings."""
    if prepared.solution == "none":
        return
    native_reuse = prepared.document.get("nativeBuildReuse", False)
    flags = build_flags()
    restore_options = ["--force-evaluate"] if native_reuse else []
    from build_projects import preflight
    preflight(prepared)
    solution = prepared.document["solution"]
    sdk_solution = str(contained_path(prepared.root, solution, kind="solution"))
    run_command(["dotnet", "restore", sdk_solution, *restore_options, *flags], prepared.root)
    run_command(["dotnet", "build", sdk_solution, "--no-restore", *flags], prepared.root)
    from build_projects import build_declared
    build_declared(prepared, flags, run_command)
    additional = tuple(prepared.document["tests"].get("additional", []))
    if additional:
        members = set(solution_projects(prepared.root, solution))
        for project in sorted(set(additional) - members):
            sdk_project = contained_path(prepared.root, project, kind="additional test project")
            if not sdk_project.is_file():
                raise PipelineError(f"additional test project does not exist: {project}")
            run_command(["dotnet", "restore", str(sdk_project), *restore_options, *flags], prepared.root)
            run_command(["dotnet", "build", str(sdk_project), "--no-restore", *flags], prepared.root)
        # Reject product/library paths admitted as tests in the stage-2 contract.
        discover_test_projects(prepared.root, solution, additional)
    if native_reuse and publish_native_build:
        seal_native_build(prepared, set(solution_projects(prepared.root, solution)) | set(additional), flags)


def seal_native_build(prepared: PreparedConfig, built_projects: set[str], flags: list[str]) -> None:
    """Prepare the pinned composition and seal native entries from the completed CI build."""
    from tempfile import mkdtemp

    scratch = os.environ.get("RUNNER_TEMP") or os.environ.get("TMPDIR")
    if not scratch:
        raise PipelineError("prepared native builds require a job-owned temporary directory")
    manifest = contained_path(prepared.root, prepared.document["moduleManifest"], kind="module manifest")
    declaration = _read_json(manifest)
    if not isinstance(declaration, dict) or declaration.get("schema") != "hexalith.module-manifest.v2":
        raise PipelineError("prepared native builds require a v2 module declaration")
    targets: dict[str, dict[str, str]] = {}
    tests: list[dict[str, str]] = []
    for module in declaration["modules"]:
        for profile in module.get("tests", []):
            if profile["mode"] != "package" or profile["executor"] not in ("mtp", "vstest"):
                continue
            project = profile["entry"]
            if project not in built_projects:
                raise PipelineError(f"{project}: selected native test was absent from the audited build")
            if project not in targets:
                properties = evaluated_properties(prepared.root, project, properties=(*PROPERTIES, "ProjectAssetsFile"), flags=flags)
                frameworks = target_frameworks(properties)
                if len(frameworks) == 1 and not properties["TargetFramework"]:
                    properties = evaluated_properties(prepared.root, project, framework=frameworks[0],
                        properties=(*PROPERTIES, "ProjectAssetsFile"), flags=flags)
                if len(frameworks) > 1 or not all(properties[key] for key in ("TargetFramework", "TargetPath", "ProjectAssetsFile")):
                    raise PipelineError(f"{project}: prepared native test requires a single evaluated runnable target")
                targets[project] = properties
            selected = targets[project]
            tests.append({"role": "test." + profile["name"], "entry": selected["TargetPath"],
                          "assets": selected["ProjectAssetsFile"], "project": str(contained_path(prepared.root, project, kind="native project"))})
    if not tests:
        raise PipelineError("the audited manifest declared no native package profiles")
    declared_profiles = {item["role"].removeprefix("test.") for item in tests}
    attached_map = prepared.document.get("nativeAttachedProfiles") or {}
    for attached_profile, owner_profile in attached_map.items():
        if attached_profile not in declared_profiles or owner_profile not in declared_profiles:
            raise PipelineError("nativeAttachedProfiles must reference declared native package profiles")

    import shutil
    private = Path(mkdtemp(prefix="hexalith-native-build-", dir=scratch))
    try:
        inputs = private / "inputs.json"
        inputs.write_text(json.dumps(tests), encoding="utf-8")
        workspace = private / "prepared"
        output = run_command(["dotnet", "tool", "run", "hexalith-module", "--", "prepare-native-build",
                              "--manifest", str(manifest), "--build-inputs", str(inputs),
                              "--workspace", str(workspace), "--output", "json"], prepared.root, capture=True)
        try:
            result = json.loads(output)
            digest = result.get("nativeBuildReceiptSha256", "") if isinstance(result, dict) else ""
        except ValueError as error:
            raise PipelineError("native producer returned malformed receipt output") from error
        if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or result.get("status") != "prepared"):
            raise PipelineError("native producer did not return an independently usable receipt digest")
        receipt = workspace / "receipt.json"
        if not receipt.is_file() or receipt.is_symlink() or any(character in str(receipt) for character in "\r\n"):
            raise PipelineError("native producer did not create a regular receipt at its reserved path")
        if os.environ.get("GITHUB_ENV"):
            with Path(os.environ["GITHUB_ENV"]).open("a", encoding="utf-8") as stream:
                stream.write(f"CI_PREPARED_NATIVE_BUILD={receipt}\nCI_PREPARED_NATIVE_BUILD_SHA256={digest}\n")
        publish_outputs({"prepared-native-build": str(receipt), "prepared-native-build-sha256": digest})
    except BaseException:
        shutil.rmtree(private)
        raise
    finally:
        (private / "inputs.json").unlink(missing_ok=True)


def preparation_environment(value: str) -> bool:
    """Fail closed on unknown preparation modes; preserve means build only.

    Private qualification workers retain owner-provisioned fixture runtimes.
    This selects environment setup only and never suppresses restore or build.
    """
    if value not in ("setup", "preserve"):
        raise PipelineError("prepare environment must be setup or preserve")
    return value == "setup"


def validate_qualification_request(digest: str, ci_source: str, source: str) -> None:
    """Require exact owner-request digest and green same-source CI before preparation."""
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise PipelineError("exact lowercase authority SHA-256 is required")
    if re.fullmatch(r"[0-9a-f]{40}", source) is None or ci_source != source:
        raise PipelineError("green CI source differs from qualification source")


@contextmanager
def complete_xunit_vstest_configuration(root: Path, project: str, properties: dict[str, str], *,
                                        eval_cache: _EvaluationCache | None = None):
    """Override only generated output configs, restoring exact bytes on failure.

    The xUnit v3 VSTest adapter forwards false as an absent executable switch;
    the child can therefore reload stopOnFail=true from its output config despite
    the inline RunSettings override. Keep the source configuration untouched.
    """
    originals = {}
    with _XUNIT_CONFIG_LOCK:
        try:
            frameworks = target_frameworks(properties)
            targets = ([_eval_project(root, project, framework=value, eval_cache=eval_cache) for value in frameworks]
                       if frameworks else [properties])
            for values in targets:
                if not values["TargetPath"]:
                    raise PipelineError(f"{project}: missing evaluated test TargetPath")
                assembly = Path(values["TargetPath"])
                specific = assembly.with_name(assembly.stem + ".xunit.runner.json")
                config = specific if specific.is_file() else assembly.parent / "xunit.runner.json"
                if not config.is_file() or config in originals:
                    continue
                output_directory = assembly.parent.resolve()
                resolved = config.resolve()
                source_directory = (root / project).resolve().parent
                if (resolved.parent != output_directory or not resolved.is_relative_to(root.resolve())
                        or source_directory.is_relative_to(output_directory)):
                    raise PipelineError(f"{config}: refusing to override a source runner configuration")
                if run_command(["git", "ls-files", "--", resolved.name], output_directory, capture=True):
                    raise PipelineError(f"{config}: refusing to override a tracked runner configuration")
                document = _read_json(config)
                if not isinstance(document, dict):
                    raise PipelineError(f"{config}: xUnit configuration must be an object")
                originals[config] = config.read_bytes()
                document["stopOnFail"] = False
                config.write_text(json.dumps(document), encoding="utf-8")
            yield
        finally:
            for path, content in originals.items():
                path.write_bytes(content)


def validate_test_policy(root: Path, projects: tuple[str, ...], *, runner: str,
                         minimum_expected_tests: dict[str, int], fail_skips: bool,
                         eval_cache: _EvaluationCache | None = None) -> None:
    """Reject unsupported count/skip policies before any project starts testing."""
    if (not isinstance(minimum_expected_tests, dict) or type(fail_skips) is not bool
            or any(not isinstance(project, str) or type(minimum) is not int or minimum <= 0
                   for project, minimum in minimum_expected_tests.items())):
        raise PipelineError("invalid minimumExpectedTests or failSkips test policy")
    selected = projects if fail_skips else tuple(project for project in projects if project in minimum_expected_tests)
    if selected and runner != "Microsoft.Testing.Platform":
        raise PipelineError("minimumExpectedTests and failSkips require Microsoft.Testing.Platform with xUnit")

    def check_project(project: str) -> None:
        properties = _eval_project(root, project, eval_cache=eval_cache)
        targets = [_eval_project(root, project, framework=framework, eval_cache=eval_cache)
                   for framework in target_frameworks(properties)] or [properties]
        if not all(values["XunitTestProject"].lower() == "true" for values in targets):
            raise PipelineError(f"{project}: minimumExpectedTests and failSkips require Microsoft.Testing.Platform with xUnit")

    if len(selected) > 1:
        with ThreadPoolExecutor(max_workers=_evaluation_workers(len(selected))) as pool:
            futures = [pool.submit(check_project, project) for project in selected]
            for future in futures:
                future.result()
    else:
        for project in selected:
            check_project(project)


def execute_test_projects(root: Path, projects: tuple[str, ...], *, runner: str, stage: str,
                          minimum_expected_tests: dict[str, int] | None = None, fail_skips: bool = False,
                          reports: dict | None = None,
                          job_timeout_minutes: int | float | None = None,
                          parallel: bool = False,
                          max_workers: int | None = None,
                          eval_cache: _EvaluationCache | None = None) -> None:
    """Finish every test in a project; stop before the next failing-project successor."""
    if runner not in ("VSTest", "Microsoft.Testing.Platform"):
        raise PipelineError(f"unsupported test runner: {runner!r}")
    minimum_expected_tests = {} if minimum_expected_tests is None else minimum_expected_tests
    cache = eval_cache if eval_cache is not None else _EvaluationCache()
    validate_test_policy(root, projects, runner=runner,
                         minimum_expected_tests=minimum_expected_tests, fail_skips=fail_skips,
                         eval_cache=cache)
    coverage = (reports or {}).get("coverage", {})
    if coverage.get("collector") == "coverlet-mtp" and runner != "Microsoft.Testing.Platform":
        raise PipelineError("coverlet-mtp requires Microsoft.Testing.Platform")
    budget_seconds = _job_budget_seconds(job_timeout_minutes)
    per_project_limit = test_project_timeout_seconds(budget_seconds)
    budget_deadline = _job_budget_deadline(job_timeout_minutes, budget_seconds=budget_seconds)
    session = ci_reports.ReportSession(root, stage, projects, reports) if reports is not None else None
    ordered_projects = tuple(sorted(projects))
    run_parallel = parallel and len(ordered_projects) > 1
    stop_starting = threading.Event()

    def run_one(project: str) -> tuple[BaseException | None, BaseException | None]:
        if run_parallel and stop_starting.is_set():
            return None, None
        if not run_parallel:
            print(f"{stage} tests: {project}", flush=True)
        selector = ["--project", project] if runner == "Microsoft.Testing.Platform" else [project]
        options = []
        properties = _eval_project(root, project, eval_cache=cache)
        # A cross-targeting outer evaluation has no package-imported xUnit
        # identity; each inner build carries it.
        targets = [_eval_project(root, project, framework=framework, eval_cache=cache)
                   for framework in target_frameworks(properties)] or [properties]
        xunit = any(values["XunitTestProject"].lower() == "true" for values in targets)
        if xunit:
            # Override only xUnit's early-stop setting; preserve its other settings
            # and leave non-xUnit applications free of framework-specific options.
            options = (["--stop-on-fail", "off"] if runner == "Microsoft.Testing.Platform"
                       else ["--", "xUnit.StopOnFail=false"])
        if project in minimum_expected_tests:
            options.extend(("--minimum-expected-tests", str(minimum_expected_tests[project])))
        if fail_skips:
            options.extend(("--fail-skips", "on"))
        # A reported multi-target project gets an independent native invocation
        # and output directory for every TFM; complete tests still run unfiltered.
        frameworks = target_frameworks(properties) if session else []
        project_deadline = time.monotonic() + per_project_limit
        first_failure: BaseException | None = None
        first_product_failure: BaseException | None = None
        captured_chunks: list[str] = []
        for framework in frameworks or [""]:
            target = f"{project} ({framework})" if framework else project
            now = time.monotonic()
            remaining_job = None if budget_deadline is None else budget_deadline - now
            if remaining_job is not None and remaining_job <= 0:
                budget_error = CommandTimeoutError(
                    f"{stage} tests exceeded remaining job timeout budget before starting {target}"
                )
                if first_product_failure is not None:
                    with _OUTPUT_LOCK:
                        print(budget_error, file=sys.stderr, flush=True)
                    break
                if run_parallel:
                    stop_starting.set()
                    return budget_error, budget_error
                raise budget_error
            remaining_project = project_deadline - now
            if remaining_project <= 0:
                project_error = CommandTimeoutError(
                    f"{stage} tests exceeded per-project timeout ({_format_timeout(per_project_limit)}) before starting {target}"
                )
                if first_product_failure is not None:
                    with _OUTPUT_LOCK:
                        print(project_error, file=sys.stderr, flush=True)
                    break
                if run_parallel:
                    stop_starting.set()
                    return project_error, project_error
                raise project_error
            invocation_timeout = remaining_project if remaining_job is None else min(remaining_project, remaining_job)
            directory = session.directory_for(project, framework) if session else None
            reporting = session.options(project, directory, runner=runner, xunit=xunit) if session else []
            arguments = ["dotnet", "test", *selector, "--no-build", "--no-restore", *test_flags(runner)]
            if framework:
                arguments.extend(("--framework", framework))
            arguments.extend((*reporting, *options))
            cmd_kwargs: dict[str, Any] = {"timeout": invocation_timeout}
            if run_parallel:
                cmd_kwargs["capture"] = True
            try:
                if xunit and runner == "VSTest":
                    with complete_xunit_vstest_configuration(root, project, properties, eval_cache=cache):
                        out = run_command(arguments, root, **cmd_kwargs)
                else:
                    out = run_command(arguments, root, **cmd_kwargs)
                if run_parallel and out:
                    captured_chunks.append(out)
            except CommandTimeoutError as timeout_error:
                formatted_timeout = CommandTimeoutError(
                    f"{stage} tests timed out after {_format_timeout(invocation_timeout)}: {target}"
                )
                formatted_timeout.__cause__ = timeout_error
                if first_product_failure is None:
                    first_product_failure = formatted_timeout
                else:
                    with _OUTPUT_LOCK:
                        print(formatted_timeout, file=sys.stderr, flush=True)
                if session:
                    try:
                        session.record(project, framework, directory, success=False)
                    except ConfigError as report_error:
                        with _OUTPUT_LOCK:
                            print(f"Test report diagnostics: {report_error}", file=sys.stderr, flush=True)
                if first_failure is None:
                    first_failure = formatted_timeout
                if run_parallel:
                    stop_starting.set()
                break  # Stop immediately once a project invocation times out.
            except ConfigError as product_error:
                if first_product_failure is None:
                    first_product_failure = product_error
                if session:
                    try:
                        session.record(project, framework, directory, success=False)
                    except ConfigError as report_error:
                        with _OUTPUT_LOCK:
                            print(f"Test report diagnostics: {report_error}", file=sys.stderr, flush=True)
                if first_failure is None:
                    first_failure = product_error
                if run_parallel:
                    stop_starting.set()
                continue  # Complete the same project's remaining frameworks.
            if session:
                try:
                    session.record(project, framework, directory, success=True)
                except ConfigError as report_error:
                    if first_failure is None:
                        first_failure = report_error
                    if run_parallel:
                        stop_starting.set()
        if run_parallel:
            with _OUTPUT_LOCK:
                print(f"{stage} tests: {project}", flush=True)
                if captured_chunks:
                    print("".join(captured_chunks), end="", flush=True)
        return first_product_failure, first_failure

    if run_parallel:
        workers = max(1, min(len(ordered_projects), max_workers or min(os.cpu_count() or 4, 4)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(run_one, project) for project in ordered_projects]
            outcomes = [future.result() for future in futures]
        for first_product_failure, first_failure in outcomes:
            if first_product_failure is not None:
                raise first_product_failure
            if first_failure is not None:
                raise first_failure
    else:
        for project in ordered_projects:
            first_product_failure, first_failure = run_one(project)
            if first_product_failure is not None:
                raise first_product_failure
            if first_failure is not None:
                raise first_failure
    if session:
        session.finish()


def execute_unit_projects(root: Path, projects: tuple[str, ...], *, runner: str,
                          minimum_expected_tests: dict[str, int] | None = None, fail_skips: bool = False,
                          reports: dict | None = None,
                          job_timeout_minutes: int | float | None = None,
                          parallel: bool = False,
                          max_workers: int | None = None,
                          eval_cache: _EvaluationCache | None = None) -> None:
    """Keep the stages 1–3 Python API while sharing complete-project semantics."""
    extra: dict[str, Any] = {}
    if reports is not None:
        extra["reports"] = reports
    if job_timeout_minutes is not None:
        extra["job_timeout_minutes"] = job_timeout_minutes
    if parallel:
        extra["parallel"] = True
    if max_workers is not None:
        extra["max_workers"] = max_workers
    if eval_cache is not None:
        extra["eval_cache"] = eval_cache
    execute_test_projects(root, projects, runner=runner, stage="Unit",
                          minimum_expected_tests=minimum_expected_tests, fail_skips=fail_skips, **extra)


def classified_projects(prepared: PreparedConfig, *, repository: str, module_root: str = "",
                        eval_cache: _EvaluationCache | None = None) -> TestProjects:
    """Discover and validate the one AD-13 classification shared by both stages."""
    if prepared.solution == "none":
        return TestProjects((), (), ())
    cache = eval_cache if eval_cache is not None else _EvaluationCache()
    additional = tuple(prepared.document["tests"].get("additional", []))
    projects = (discover_test_projects(prepared.root, prepared.document["solution"], additional, eval_cache=cache)
                if additional else discover_test_projects(prepared.root, prepared.document["solution"], eval_cache=cache))
    classified = classify_projects(projects, prepared.document, repository=repository, module_root=module_root)
    validate_test_policy(prepared.root, classified.unit + classified.integration, runner=test_runner(prepared.root),
                         minimum_expected_tests=prepared.document["tests"]["minimumExpectedTests"],
                         fail_skips=prepared.document["tests"]["failSkips"], eval_cache=cache)
    print(json.dumps({"unit": classified.unit, "integration": classified.integration,
                      "excluded": classified.excluded}), flush=True)
    return classified


def run_unit_tests(prepared: PreparedConfig, *, repository: str, module_root: str = "",
                   parallel: bool = False, max_workers: int | None = None) -> TestProjects:
    """Discover, classify and execute only stage 3, retaining local-check behavior."""
    cache = _EvaluationCache()
    classified = classified_projects(prepared, repository=repository, module_root=module_root, eval_cache=cache)
    if prepared.solution == "none":
        return classified
    extra: dict[str, Any] = {"eval_cache": cache}
    if "reports" in prepared.document["tests"]:
        extra["reports"] = prepared.document["tests"]["reports"]
    if parallel:
        extra["parallel"] = True
    if max_workers is not None:
        extra["max_workers"] = max_workers
    execute_unit_projects(prepared.root, classified.unit, runner=test_runner(prepared.root),
                          minimum_expected_tests=prepared.document["tests"]["minimumExpectedTests"],
                          fail_skips=prepared.document["tests"]["failSkips"],
                          job_timeout_minutes=prepared.document.get("job-timeout-minutes", prepared.document.get("ciTimeoutMinutes")),
                          **extra)
    reports = prepared.document["tests"].get("reports")
    if reports is not None:
        coverage = reports.get("coverage")
        unit_only = coverage is not None and set(coverage["projects"]) <= set(classified.unit)
        ci_reports.aggregate_reports(prepared.root, reports, ("Unit",), enforce=unit_only)
    return classified


def run_readme_samples(prepared: PreparedConfig, *, tfm: str | None = None) -> None:
    if prepared.solution != "none" and prepared.document.get("readmeSamples"):
        from readme_samples import execute
        execute(prepared, tfm=tfm)


def stage_state(prepared: PreparedConfig, classified: TestProjects) -> dict[str, Any]:
    """Bind the successful unit classification to its validated module inputs."""
    result = {"root": str(prepared.root), "document": prepared.document,
            "runner": test_runner(prepared.root) if prepared.solution != "none" else "",
            "projects": {name: list(getattr(classified, name)) for name in ("unit", "integration", "excluded")}}
    if "reports" in prepared.document["tests"]:
        result["unitReports"] = ci_reports.stage_manifest(prepared.root, "Unit", prepared.document["tests"]["reports"])
    return result


def runner_owned_project(prepared: PreparedConfig, classified: TestProjects) -> RunnerOwnedPlan | None:
    """Reserve manifest-bound projects for their package profiles, never bare dotnet test."""
    if not prepared.document.get("nativeBuildReuse", False):
        return None

    manifest = contained_path(prepared.root, prepared.document["moduleManifest"], kind="module manifest")
    document = _read_json(manifest)
    if not isinstance(document, dict) or document.get("schema") != "hexalith.module-manifest.v2":
        raise PipelineError("runner-owned integration requires a v2 module declaration")
    try:
        native = [test for module in document["modules"] for test in module.get("tests", [])
                  if test["executor"] in ("mtp", "vstest")]
        if any(not isinstance(test["entry"], str) or not isinstance(test["name"], str) for test in native):
            raise TypeError("native test entry and name must be strings")
        package = [(test["entry"], test["name"]) for test in native if test["mode"] == "package"]
    except (KeyError, TypeError, AttributeError) as error:
        raise PipelineError("runner-owned integration requires well-formed native test declarations") from error
    package_projects = {project for project, _ in package}
    if not package or any(test["entry"] in classified.integration and test["entry"] not in package_projects
                          for test in native):
        raise PipelineError("shared runner-owned integration requires at least one native package profile with no unpaired source projects")
    seen_profiles: set[str] = set()
    package_by_profile: dict[str, str] = {}
    for project, profile in package:
        if (not isinstance(profile, str) or len(profile) > 63
                or PROFILE_NAME.fullmatch(profile) is None
                or profile in seen_profiles
                or sum(test["name"] == profile for test in native) != 1
                or project not in classified.integration):
            raise PipelineError("runner-owned package profile must uniquely select a classified integration project")
        seen_profiles.add(profile)
        package_by_profile[profile] = project
    if "reports" in prepared.document["tests"]:
        raise PipelineError("shared test report aggregation cannot include runner-owned integration reports")
    attached_map = prepared.document.get("nativeAttachedProfiles") or {}
    if not isinstance(attached_map, dict):
        raise PipelineError("nativeAttachedProfiles must map attached profiles to owner profiles")
    attached_by_owner: dict[str, list[tuple[str, str]]] = {}
    for attached_profile, owner_profile in attached_map.items():
        if attached_profile not in package_by_profile or owner_profile not in package_by_profile:
            raise PipelineError("nativeAttachedProfiles must reference declared native package profiles")
        if attached_profile == owner_profile or owner_profile in attached_map:
            raise PipelineError("nativeAttachedProfiles cannot target itself or chain/cycle through another attached profile")
        attached_by_owner.setdefault(owner_profile, []).append((package_by_profile[attached_profile], attached_profile))
    standalone = [(project, profile) for project, profile in package if profile not in attached_map]
    if not standalone:
        raise PipelineError("runner-owned integration requires at least one standalone owner package profile")
    owners = tuple(
        RunnerOwnedProfile(
            project=project,
            profile=profile,
            attached=tuple(sorted(attached_by_owner.get(profile, ()))),
        )
        for project, profile in sorted(standalone)
    )
    multi_profile = len(package) > 1 or bool(attached_map)
    return RunnerOwnedPlan(owners=owners, projects=frozenset(package_projects), multi_profile=multi_profile)


def integration_owner_helper():
    """Use the running Builds revision's integration owner and cleanup code."""
    spec = importlib.util.spec_from_file_location("_shared_integration_owner", OWNER_HELPER)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    return helper


def owner_paths(workspace: Path, helper, profile: str | None = None) -> tuple[Path, Path]:
    evidence_root = workspace / "TestResults/shared-ci/runner-owned"
    if profile is None:
        return helper.job_root("RUNNER_TEMP") / "hexalith-ci-owner.json", evidence_root
    return helper.owner_slot_receipt(helper.job_root("RUNNER_TEMP"), profile), evidence_root / profile


def execute_runner_owned_project(prepared: PreparedConfig, project: str, profile: str, *,
                                 attached: tuple[tuple[str, str], ...] = (),
                                 multi_profile: bool = False) -> None:
    helper = integration_owner_helper()
    try:
        receipt, evidence = owner_paths(prepared.workspace, helper, profile if multi_profile else None)
        timeout = helper.derived_timeout(helper.DEFAULT_STEP_TIMEOUT_MINUTES,
                                        int(os.environ["CI_JOB_TIMEOUT_MINUTES"]),
                                        int(os.environ["CI_JOB_STARTED_EPOCH"]))
        minimums = prepared.document["tests"]["minimumExpectedTests"]
        extra: dict[str, Any] = {}
        if attached:
            evidence_root = prepared.workspace / "TestResults/shared-ci/runner-owned"
            extra["attached_profiles"] = [attached_profile for _, attached_profile in attached]
            extra["attached_minimum_tests"] = {
                attached_profile: minimums.get(attached_project, 1)
                for attached_project, attached_profile in attached
            }
            extra["attached_evidence"] = {
                attached_profile: evidence_root / attached_profile
                for _, attached_profile in attached
            }
        result = helper.run_integration(
            prepared.root, prepared.document["moduleManifest"], [profile], receipt, evidence, timeout,
            prepared_native_build=True, minimum_tests=minimums.get(project, 1), **extra)
    except (OSError, ValueError, KeyError) as error:
        raise PipelineError(f"{project}: runner-owned package integration refused: {error}") from error
    if result:
        raise PipelineError(f"{project}: runner-owned package integration failed ({result}); see {evidence}", result)


def finalize_integration_owner(workspace: Path, repository: str, module_root: str) -> None:
    helper = integration_owner_helper()
    try:
        workspace = workspace.resolve()
        if module_root and repository != BUILDS_REPOSITORY:
            raise PipelineError("module-root is a test-only Builds input")
        root = contained_path(workspace, module_root, kind="module-root") if module_root else workspace
        _, evidence_root = owner_paths(workspace, helper)
        result = helper.finalize_all(root, evidence_root, job_status=os.environ.get("CI_JOB_STATUS", ""))
    except (OSError, ValueError, KeyError) as error:
        raise PipelineError(f"runner-owned package integration cleanup refused: {error}") from error
    if result:
        raise PipelineError(f"runner-owned package integration cleanup failed ({result}); see {evidence_root}", result)


def run_integration_tests(prepared: PreparedConfig, *, repository: str, module_root: str = "",
                          expected_state: dict[str, Any] | None = None) -> TestProjects:
    """Execute stage 4 projects without checkout, restore, build or setup."""
    if prepared.document.get("nativeBuildReuse") and expected_state is None:
        raise PipelineError("runner-owned integration requires the successful unit stage state")
    cache = _EvaluationCache()
    classified = classified_projects(prepared, repository=repository, module_root=module_root, eval_cache=cache)
    if "reports" in prepared.document["tests"]:
        ci_reports.stage_manifest(prepared.root, "Unit", prepared.document["tests"]["reports"])
    if expected_state is not None and stage_state(prepared, classified) != expected_state:
        raise PipelineError("CI configuration, runner or test classification changed after unit tests")
    if prepared.solution != "none":
        owned = runner_owned_project(prepared, classified)
        options = dict(runner=test_runner(prepared.root), stage="Integration",
                       minimum_expected_tests=prepared.document["tests"]["minimumExpectedTests"],
                       fail_skips=prepared.document["tests"]["failSkips"],
                       job_timeout_minutes=prepared.document.get("job-timeout-minutes", prepared.document.get("ciTimeoutMinutes")),
                       eval_cache=cache,
                       **({"reports": prepared.document["tests"]["reports"]} if "reports" in prepared.document["tests"] else {}))
        if owned is None:
            execute_test_projects(prepared.root, classified.integration, **options)
        elif not owned.multi_profile:
            owner = owned.owners[0]
            index = classified.integration.index(owner.project)
            execute_test_projects(prepared.root, classified.integration[:index], **options)
            execute_runner_owned_project(prepared, owner.project, owner.profile)
            execute_test_projects(prepared.root, classified.integration[index + 1:], **options)
        else:
            owners_by_project: dict[str, list[RunnerOwnedProfile]] = {}
            for owner in owned.owners:
                owners_by_project.setdefault(owner.project, []).append(owner)
            direct_batch: list[str] = []
            for project in classified.integration:
                if project not in owned.projects:
                    direct_batch.append(project)
                    continue
                project_owners = owners_by_project.get(project)
                if not project_owners:
                    continue
                if direct_batch:
                    execute_test_projects(prepared.root, tuple(direct_batch), **options)
                    direct_batch.clear()
                for owner in project_owners:
                    execute_runner_owned_project(
                        prepared, owner.project, owner.profile,
                        attached=owner.attached, multi_profile=True)
            if direct_batch:
                execute_test_projects(prepared.root, tuple(direct_batch), **options)
        if "reports" in prepared.document["tests"]:
            ci_reports.aggregate_reports(prepared.root, prepared.document["tests"]["reports"],
                                         ("Unit", "Integration"), enforce=True)
    return classified


def write_stage_outputs(prepared: PreparedConfig, classified: TestProjects, *, infer_browsers: bool = True,
                        prepare_shared_inputs: bool = False) -> None:
    """Publish environment and hook gates only after successful unit execution."""
    active = prepared.solution != "none"
    document = prepared.document
    values = {name: str(active and document[name]).lower() for name in ("dapr", "registry", "dotnetTools")}
    values["npmWorkspaces"] = json.dumps(document["npmWorkspaces"] if active else [])
    prerequisites = {key: value for key, value in document.get("prerequisites", {}).items() if key != "rollout"}
    values["prerequisites"] = json.dumps(prerequisites if active else {})
    if active and prepare_shared_inputs:
        if document.get("prerequisites", {}).get("rollout"):
            values.update({"prepared-inputs": "true", "rollout-inputs": "true"})
        elif document.get("preparedOci"):
            values["prepared-inputs"] = "true"
    values["additional-projects"] = json.dumps(document["tests"].get("additional", []) if active else [])
    # Optional additive capability: old complete v1 documents remain valid.
    values["readmeSamples"] = str(active and document.get("readmeSamples", False)).lower()
    values["aspire"] = str(active and document.get("aspire", False)).lower()
    values["browsers"] = str(active and (document["browsers"] or infer_browsers and any(
        "E2E" in Path(project).stem for project in classified.integration))).lower()
    values.update({hook: str(active and hook in document["hooks"]).lower()
                   for hook in ("after-unit-tests", "after-integration-tests")})
    publish_outputs(values)


def write_outputs(prepared: PreparedConfig, *, repository: str = "") -> None:
    """Expose validated workspace-relative inputs for future Windows prepare."""
    prefix = f"{prepared.root.relative_to(prepared.workspace).as_posix()}/" if prepared.root != prepared.workspace else ""
    manifest = prepared.document.get("moduleManifest")
    checkout = prepared.document.get("windowsCheckout")
    revision = ""
    if checkout is not None:
        revision = run_command(["git", "rev-parse", "--verify", "HEAD^{commit}"], prepared.workspace, capture=True).strip()
        if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision) is None:
            raise PipelineError("validated Windows checkout requires an exact committed source revision")
    values = {"solution": prepared.solution, "global-json": prepared.global_json,
              "submodules": json.dumps(prepared.submodules),
              "additional-test-projects": json.dumps([prefix + project for project in prepared.document["tests"].get("additional", [])]),
              "module-manifest": prefix + manifest if manifest else "",
              "windows-checkout": json.dumps(checkout, separators=(",", ":")),
              "source-revision": revision}
    if manifest:
        from module_preparation import accepted_authority
        values["module-authority"] = json.dumps(accepted_authority(prepared,
            repository=repository or os.environ.get("CI_REPOSITORY", ""), fetch_tags=True), separators=(",", ":"))
    else:
        values["module-authority"] = ""
    publish_outputs(values)


def publish_outputs(values: dict[str, str]) -> None:
    """Write validated single-line values to the Actions output channel."""
    if os.environ.get("GITHUB_OUTPUT"):
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
            for name, value in values.items():
                # JSON encoding handles submodule strings; path values were validated.
                if "\n" in value or "\r" in value:
                    raise PipelineError(f"invalid workflow output: {name}")
                stream.write(f"{name}={value}\n")
    print(json.dumps(values), flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=os.environ.get("GITHUB_WORKSPACE", "."))
    parser.add_argument("--repository", default=os.environ.get("CI_REPOSITORY"), required=not os.environ.get("CI_REPOSITORY"))
    parser.add_argument("--module-root", default=os.environ.get("CI_MODULE_ROOT", ""))
    parser.add_argument("--expected-source", default=os.environ.get("CI_EXPECTED_SOURCE", ""))
    parser.add_argument("--tfm", choices=(README_TFM,), help="Confirm the README sample target (.NET 11 only)")
    parser.add_argument("--phase", choices=("prepare", "build", "unit", "samples", "integration", "finalize-integration", "all"), default="all")
    args = parser.parse_args()
    try:
        if sys.version_info < (3, 12):
            raise PipelineError("Python 3.12 or later is required")
        if args.phase == "finalize-integration":
            finalize_integration_owner(args.workspace, args.repository, args.module_root)
            return 0
        prepared = prepare_config(args.workspace, repository=args.repository,
                                  module_root=args.module_root, expected_source=args.expected_source)
        if args.phase in ("prepare", "all"):
            summary = os.environ.get("GITHUB_STEP_SUMMARY")
            check_documentation(prepared, args.repository, summary=Path(summary) if summary else None)
            initialize_submodules(prepared)
            write_outputs(prepared, repository=args.repository)
        if args.phase in ("build", "unit", "samples", "integration", "all") and (prepared.document.get("moduleManifest") or prepared.document.get("publishedBuilds")):
            from module_preparation import STATE_VARIABLE, ensure_for_job
            if (args.phase == "integration" and prepared.document.get("nativeBuildReuse")
                    and (not os.environ.get(STATE_VARIABLE) or not os.environ.get("CI_STAGE_STATE"))):
                raise PipelineError("runner-owned integration requires prior verified build and unit stage handoffs")
            ensure_for_job(prepared, repository=args.repository)
        if args.phase in ("build", "all"):
            restore_and_build(prepared, publish_native_build=True)
        if args.phase in ("unit", "all"):
            classified = run_unit_tests(prepared, repository=args.repository, module_root=args.module_root)
            if args.phase == "unit" and "debugSource" in prepared.document["tests"]:
                from ci_debug_source import qualify
                qualify(prepared)
            if args.phase == "unit" and os.environ.get("CI_STAGE_STATE"):
                Path(os.environ["CI_STAGE_STATE"]).write_text(
                    json.dumps(stage_state(prepared, classified)), encoding="utf-8")
            write_stage_outputs(prepared, classified, prepare_shared_inputs=args.phase == "unit")
        if args.phase == "samples":
            state_path = os.environ.get("CI_STAGE_STATE")
            state = _read_json(Path(state_path)) if state_path else None
            if (not isinstance(state, dict) or state.get("document") != prepared.document
                    or state.get("root") != str(prepared.root)):
                raise PipelineError("README samples require matching successful unit stage state")
        if args.phase in ("samples", "all"):
            run_readme_samples(prepared, tfm=args.tfm)
        if args.phase == "integration":
            expected = _read_json(Path(os.environ["CI_STAGE_STATE"])) if os.environ.get("CI_STAGE_STATE") else None
            if os.environ.get("CI_STAGE_STATE") and not isinstance(expected, dict):
                raise PipelineError("invalid successful unit stage state")
            run_integration_tests(prepared, repository=args.repository, module_root=args.module_root,
                                  expected_state=expected)
        return 0
    except ConfigError as error:
        print(error, file=sys.stderr)
        return getattr(error, "returncode", 1)


if __name__ == "__main__":
    raise SystemExit(main())
