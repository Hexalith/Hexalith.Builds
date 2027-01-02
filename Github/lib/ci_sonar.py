#!/usr/bin/env python3
"""Shared, stdlib-only SonarQube Cloud Secretless OIDC analysis runtime.

Workflow-owned composite Github/ci-sonar executes this script with `python3 -I`
from the running Builds commit. Credentials never enter GITHUB_ENV, CLI flags,
.sonarqube/conf/, product build/test child processes, hooks, or artifacts.
"""

from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Mapping
import xml.etree.ElementTree as ET
import urllib.error
import urllib.parse
import urllib.request

# -I excludes the script directory. Only this workflow-owned directory is added.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_config import BUILDS_REPOSITORY, COVERLET_FILTERS, ConfigError, _read_json, load_config
import ci_pipeline
import ci_reports


NUGET_CONFIG = Path(__file__).resolve().parents[2] / "NuGet.ci.Config"
SONAR_SCANNER_VERSION = "12.2.0"
DEFAULT_JOB_TIMEOUT_MINUTES = 45.0
DEFAULT_CE_TIMEOUT_SECONDS = 300.0
DEFAULT_CE_POLL_INTERVAL_SECONDS = 5.0
DEFAULT_COVERAGE_REL_DIR = "TestResults/sonar-coverage"

PROJECT_KEY_RE = re.compile(r"\AHexalith_[A-Za-z0-9._-]+\Z", re.ASCII)
ORGANIZATION_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z", re.ASCII)
SHA_RE = re.compile(r"\A[0-9a-fA-F]{40}\Z", re.ASCII)
SDK_VERSION_RE = re.compile(r"\A(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\Z", re.ASCII)

ALLOWED_SONARCLOUD_PROPERTIES = frozenset((
    "sonar.exclusions",
    "sonar.coverage.exclusions",
    "sonar.cpd.exclusions",
    "sonar.test.exclusions",
    "sonar.inclusions",
    "sonar.test.inclusions",
))

SENSITIVE_ENV_EXACT = frozenset((
    "SONAR_TOKEN",
    "SONARQUBE_SCANNER_PARAMS",
    "GITHUB_TOKEN",
    "GH_TOKEN",
))
SENSITIVE_ENV_PREFIXES = ("ACTIONS_ID_TOKEN_REQUEST_",)


class SonarError(ConfigError):
    """Fail-closed SonarQube analysis error."""

    def __init__(self, message: str, returncode: int = 1):
        super().__init__(message)
        self.returncode = returncode if returncode > 0 else 1


@dataclass(frozen=True)
class RegionConfig:
    """Resolved SonarQube Cloud region endpoints and scanner setting."""

    auth_region: str
    base_url: str
    scanner_region: str


SONAR_REGIONS: dict[str, RegionConfig] = {
    "": RegionConfig(auth_region="eu", base_url="https://sonarcloud.io", scanner_region=""),
    "eu": RegionConfig(auth_region="eu", base_url="https://sonarcloud.io", scanner_region=""),
    "us": RegionConfig(auth_region="us", base_url="https://sonarqube.us", scanner_region="us"),
    "au": RegionConfig(auth_region="au", base_url="https://sonarqube.au", scanner_region="au"),
}


@dataclass(frozen=True)
class GateDecision:
    """Outcome of the pre-checkout trusted main-branch analysis gate."""

    run: bool
    auth_region: str
    reason: str


@dataclass(frozen=True)
class PreflightDecision:
    """Outcome of post-OIDC identity binding and same-SHA deduplication."""

    run: bool
    existing_analysis_id: str | None = None
    reason: str = ""


@dataclass(frozen=True)
class ReportTask:
    """Validated metadata parsed from SonarScanner report-task.txt."""

    project_key: str
    ce_task_id: str
    dashboard_url: str
    server_url: str
    ce_task_url: str


@dataclass(frozen=True)
class CeResult:
    """Terminal Compute Engine task status."""

    task_id: str
    status: str
    analysis_id: str


@dataclass(frozen=True)
class AnalysisMetrics:
    """Observed SonarQube Cloud quality gate and measured coverage."""

    quality_gate: str
    coverage: str


@dataclass(frozen=True)
class AnalysisOutcome:
    """Completed analysis outcome recorded to the job summary."""

    source_sha: str
    run_url: str
    analysis_url: str
    analysis_id: str
    ce_task_id: str
    quality_gate: str
    coverage: str


def redact_secret(text: str, token: str) -> str:
    """Remove raw and base64-encoded token representations from diagnostic text."""
    if not token:
        return text
    token_bytes = token.encode("utf-8")
    variants = (
        token,
        base64.b64encode(token_bytes).decode("ascii"),
        base64.b64encode(token_bytes + b":").decode("ascii"),
    )
    redacted = text
    for secret in variants:
        if secret:
            redacted = redacted.replace(secret, "***")
    return redacted


def scrub_child_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a clean child environment with Sonar/GitHub/OIDC credentials stripped.

    Preserves SystemRoot and ordinary runtime variables so Windows Git/checkout
    and .NET subprocesses operate normally.
    """
    source = os.environ if env is None else env
    cleaned: dict[str, str] = {}
    for key, value in source.items():
        upper = key.upper()
        if upper in SENSITIVE_ENV_EXACT or any(upper.startswith(prefix) for prefix in SENSITIVE_ENV_PREFIXES):
            continue
        cleaned[key] = value
    cleaned["DOTNET_CLI_UI_LANGUAGE"] = "en-US"
    cleaned["DOTNET_NOLOGO"] = "1"
    return cleaned


def scanner_subprocess_env(token: str, env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build step-local environment for dotnet-sonarscanner begin/end only.

    dotnet-sonarscanner reads sonar.token from SONARQUBE_SCANNER_PARAMS without
    persisting it into .sonarqube/conf/SonarQubeAnalysisConfig.xml and without
    exposing it on CLI arguments.
    """
    if not isinstance(token, str) or not token.strip() or any(ch in token for ch in ("\r", "\n", "\x00")):
        raise SonarError("SONAR_TOKEN is missing or contains forbidden control characters")
    cleaned = scrub_child_env(env)
    cleaned["SONAR_TOKEN"] = token
    cleaned["SONARQUBE_SCANNER_PARAMS"] = json.dumps({"sonar.token": token}, separators=(",", ":"))
    return cleaned


def validate_project_key(value: str) -> str:
    if not isinstance(value, str) or PROJECT_KEY_RE.fullmatch(value) is None:
        raise SonarError(f"project-key must match ^Hexalith_[A-Za-z0-9._-]+$: {value!r}")
    return value


def validate_organization(value: str) -> str:
    if not isinstance(value, str) or ORGANIZATION_RE.fullmatch(value) is None:
        raise SonarError(f"invalid SonarQube Cloud organization: {value!r}")
    return value


def validate_solution_path(value: str) -> str:
    if (not isinstance(value, str) or not value or value.startswith("/") or "\\" in value
            or "//" in value or value.endswith("/") or "${{" in value
            or re.match(r"[A-Za-z]:", value)
            or any(part in ("", ".", "..") for part in value.split("/"))
            or any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in value)
            or not value.endswith(".slnx")):
        raise SonarError(f"solution must be a safe repository-relative .slnx path: {value!r}")
    return value


def resolve_region(value: str) -> RegionConfig:
    if not isinstance(value, str):
        raise SonarError(f"unsupported sonar-region: {value!r}")
    normalized = value.strip().lower()
    if normalized not in SONAR_REGIONS:
        raise SonarError(f"unsupported sonar-region: {value!r} (expected '', 'eu', 'us', or 'au')")
    return SONAR_REGIONS[normalized]


def validate_sha(value: str) -> str:
    if not isinstance(value, str) or SHA_RE.fullmatch(value) is None:
        raise SonarError(f"expected a 40-character commit SHA: {value!r}")
    return value.lower()


def validate_timeout_minutes(value: Any) -> float:
    if isinstance(value, bool):
        raise SonarError(f"job-timeout-minutes must be a positive number in (0, 360]: {value!r}")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return DEFAULT_JOB_TIMEOUT_MINUTES
        try:
            parsed = float(text)
        except ValueError as error:
            raise SonarError(f"job-timeout-minutes must be a positive number: {value!r}") from error
    elif isinstance(value, (int, float)):
        parsed = float(value)
    else:
        raise SonarError(f"job-timeout-minutes must be a positive number: {value!r}")
    if not math.isfinite(parsed) or not 0 < parsed <= 360:
        raise SonarError(f"job-timeout-minutes must be in (0, 360]: {value!r}")
    return parsed


def _positive_seconds(raw: str | None, default: float, label: str) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as error:
        raise SonarError(f"{label} must be a positive finite number: {raw!r}") from error
    if not math.isfinite(value) or value <= 0:
        raise SonarError(f"{label} must be a positive finite number: {raw!r}")
    return value


def append_step_summary(markdown: str, summary_path: Path | None = None) -> None:
    target = summary_path
    if target is None:
        raw = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
        if raw:
            target = Path(raw)
    if target is None:
        return
    if target.is_symlink():
        raise SonarError("GITHUB_STEP_SUMMARY must not be a symbolic link")
    with target.open("a", encoding="utf-8") as stream:
        stream.write(markdown)
        if not markdown.endswith("\n"):
            stream.write("\n")


def publish_outputs(values: Mapping[str, str], output_path: Path | None = None) -> None:
    target = output_path
    if target is None:
        raw = os.environ.get("GITHUB_OUTPUT", "").strip()
        if raw:
            target = Path(raw)
    if target is not None:
        if target.is_symlink():
            raise SonarError("GITHUB_OUTPUT must not be a symbolic link")
        with target.open("a", encoding="utf-8") as stream:
            for key, value in values.items():
                if "\n" in value or "\r" in value:
                    raise SonarError(f"invalid multiline workflow output: {key}")
                stream.write(f"{key}={value}\n")
    print(json.dumps(dict(values), sort_keys=True), flush=True)


def _format_skip_summary(*, reason: str, repository: str, event_name: str, ref: str,
                         sha: str, run_url: str, project_key: str) -> str:
    lines = [
        "### SonarQube Cloud analysis (skipped — non-credit)",
        "",
        f"- **Status:** Skipped ({reason})",
        f"- **Qualification credit:** None (non-credit skip)",
        f"- **Repository:** `{repository or 'unknown'}`",
        f"- **Event / Ref:** `{event_name or 'unknown'}` / `{ref or 'unknown'}`",
        f"- **Source SHA:** `{sha or 'unknown'}`",
    ]
    if project_key:
        lines.append(f"- **Project key:** `{project_key}`")
    if run_url:
        lines.append(f"- **CI Run URL:** {run_url}")
    return "\n".join(lines) + "\n"


def _format_dedup_summary(*, organization: str, project_key: str, sha: str, run_url: str,
                          analysis_url: str, analysis_id: str, quality_gate: str, coverage: str) -> str:
    return "\n".join([
        "### SonarQube Cloud analysis (deduplicated — existing main analysis)",
        "",
        "- **Status:** Skipped duplicate submission (completed analysis already exists for this SHA on `main`)",
        f"- **Organization:** `{organization}`",
        f"- **Project:** `{project_key}`",
        f"- **Source SHA:** `{sha}`",
        f"- **CI Run URL:** {run_url or 'unavailable'}",
        f"- **Sonar Analysis URL:** {analysis_url}",
        f"- **Existing Analysis ID:** `{analysis_id}`",
        f"- **Quality Gate:** `{quality_gate}`",
        f"- **Coverage:** `{coverage}`",
    ]) + "\n"


def _format_completed_summary(outcome: AnalysisOutcome, *, organization: str, project_key: str) -> str:
    return "\n".join([
        "### SonarQube Cloud analysis",
        "",
        "- **Status:** Completed",
        f"- **Organization:** `{organization}`",
        f"- **Project:** `{project_key}`",
        f"- **Source SHA:** `{outcome.source_sha}`",
        f"- **CI Run URL:** {outcome.run_url or 'unavailable'}",
        f"- **Sonar Analysis URL:** {outcome.analysis_url}",
        f"- **Analysis ID:** `{outcome.analysis_id}`",
        f"- **CE Task ID:** `{outcome.ce_task_id}`",
        f"- **Quality Gate:** `{outcome.quality_gate}`",
        f"- **Coverage:** `{outcome.coverage}`",
    ]) + "\n"


def evaluate_gate(*, repository: str, event_name: str, ref: str, sha: str,
                  is_fork: bool | str, enabled: bool | str, module_root: str,
                  organization: str, project_key: str, solution: str,
                  sonar_region: str = "", job_timeout_minutes: Any = DEFAULT_JOB_TIMEOUT_MINUTES,
                  run_url: str = "", summary_path: Path | None = None) -> GateDecision:
    """Enforce trusted push-to-main gate and fail closed on invalid caller inputs."""
    if not isinstance(repository, str) or not repository.strip():
        raise SonarError("trusted repository context is required")
    module_root_clean = module_root.strip() if isinstance(module_root, str) else ""
    if module_root_clean:
        if repository != BUILDS_REPOSITORY:
            raise SonarError("module-root is a test-only Builds input and is rejected outside Hexalith/Hexalith.Builds")
        reason = f"non-empty module-root fixture ({module_root_clean})"
        append_step_summary(
            _format_skip_summary(
                reason=reason, repository=repository, event_name=event_name,
                ref=ref, sha=sha, run_url=run_url, project_key=project_key,
            ),
            summary_path=summary_path,
        )
        return GateDecision(run=False, auth_region="", reason=reason)

    fork_flag = is_fork if isinstance(is_fork, bool) else str(is_fork).strip().lower() == "true"
    if fork_flag:
        reason = "fork repository"
        append_step_summary(
            _format_skip_summary(
                reason=reason, repository=repository, event_name=event_name,
                ref=ref, sha=sha, run_url=run_url, project_key=project_key,
            ),
            summary_path=summary_path,
        )
        return GateDecision(run=False, auth_region="", reason=reason)

    if isinstance(enabled, bool):
        enabled_flag = enabled
    else:
        raw_enabled = str(enabled).strip().lower()
        if raw_enabled == "true":
            enabled_flag = True
        elif raw_enabled == "false":
            enabled_flag = False
        else:
            raise SonarError(f"enabled must be a boolean true or false: {enabled!r}")
    if not enabled_flag:
        reason = "analysis disabled via enabled=false"
        append_step_summary(
            _format_skip_summary(
                reason=reason, repository=repository, event_name=event_name,
                ref=ref, sha=sha, run_url=run_url, project_key=project_key,
            ),
            summary_path=summary_path,
        )
        return GateDecision(run=False, auth_region="", reason=reason)

    if event_name != "push" or ref != "refs/heads/main":
        reason = f"non-main or non-push trigger ({event_name or 'unknown'} on {ref or 'unknown'})"
        append_step_summary(
            _format_skip_summary(
                reason=reason, repository=repository, event_name=event_name,
                ref=ref, sha=sha, run_url=run_url, project_key=project_key,
            ),
            summary_path=summary_path,
        )
        return GateDecision(run=False, auth_region="", reason=reason)

    validate_organization(organization)
    validate_project_key(project_key)
    validate_solution_path(solution)
    region = resolve_region(sonar_region)
    validate_sha(sha)
    validate_timeout_minutes(job_timeout_minutes)
    return GateDecision(run=True, auth_region=region.auth_region, reason="trusted-main-push")


def _default_run_subprocess(arguments: list[str], cwd: Path, *, env: Mapping[str, str],
                            capture: bool = False, timeout: float | None = None,
                            secret: str = "") -> str:
    try:
        result = subprocess.run(
            arguments,
            cwd=cwd,
            env=dict(env),
            text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise SonarError(
            redact_secret(f"{shlex.join(arguments)} timed out after {timeout}s", secret)
        ) from error
    except OSError as error:
        raise SonarError(
            redact_secret(f"cannot execute {arguments[0]}: {error}", secret)
        ) from error
    if result.returncode != 0:
        if capture:
            if result.stdout:
                print(redact_secret(result.stdout, secret), end="", file=sys.stderr)
            if result.stderr:
                print(redact_secret(result.stderr, secret), end="", file=sys.stderr)
        raise SonarError(
            redact_secret(f"{shlex.join(arguments)} failed ({result.returncode})", secret),
            result.returncode,
        )
    return result.stdout if capture else ""


def _git_declared_submodules(workspace: Path, *, env: Mapping[str, str],
                             runner_fn: Callable[..., str]) -> list[str]:
    if not (workspace / ".gitmodules").is_file():
        return []
    text = runner_fn(
        ["git", "config", "-z", "--file", ".gitmodules", "--get-regexp", r"^submodule\..*\.path$"],
        workspace,
        env=env,
        capture=True,
    )
    declared = [record.partition("\n")[2] for record in text.split("\0") if record]
    if len(set(declared)) != len(declared):
        raise SonarError("duplicate paths in root .gitmodules")
    return declared


def prepare_workspace(workspace: Path, *, repository: str, solution: str, sha: str,
                      env: Mapping[str, str] | None = None,
                      runner_fn: Callable[..., str] = _default_run_subprocess) -> str:
    """Validate solution/HEAD/global.json and initialize only direct root submodules."""
    workspace = workspace.resolve()
    validate_solution_path(solution)
    expected_sha = validate_sha(sha)
    clean_env = scrub_child_env(env)

    solution_path = ci_pipeline.contained_path(workspace, solution, kind="solution")
    if not solution_path.is_file():
        raise SonarError(f"solution does not exist: {solution}")

    actual_head = runner_fn(
        ["git", "rev-parse", "--verify", "HEAD^{commit}"],
        workspace,
        env=clean_env,
        capture=True,
    ).strip().lower()
    if actual_head != expected_sha:
        raise SonarError(f"checked-out HEAD ({actual_head}) does not match github.sha ({expected_sha})")

    global_json_path = workspace / "global.json"
    if not global_json_path.is_file() or global_json_path.is_symlink():
        raise SonarError("workspace global.json is required")
    sdk_doc = _read_json(global_json_path)
    if (not isinstance(sdk_doc, dict) or not isinstance(sdk_doc.get("sdk"), dict)
            or not isinstance(sdk_doc["sdk"].get("version"), str)
            or SDK_VERSION_RE.fullmatch(sdk_doc["sdk"]["version"]) is None):
        raise SonarError("global.json requires an exact numeric sdk.version")
    ci_pipeline.test_runner(workspace)

    if repository != BUILDS_REPOSITORY:
        declared = _git_declared_submodules(workspace, env=clean_env, runner_fn=runner_fn)
        ci_config_path = workspace / ".github/hexalith-ci.json"
        requested: list[str] = []
        if "references/Hexalith.Builds" in declared:
            requested.append("references/Hexalith.Builds")
        if ci_config_path.is_file() and not ci_config_path.is_symlink():
            config = load_config(ci_config_path, repository=repository)
            requested.extend(config["submodules"])
        submodules = tuple(dict.fromkeys(requested))
        if submodules:
            for path in submodules:
                ci_pipeline.contained_path(workspace, path, kind="submodule")
                if path not in declared:
                    raise SonarError(f"submodule is not declared in root .gitmodules: {path}")
                entries = [entry for entry in runner_fn(
                    ["git", "--literal-pathspecs", "ls-files", "-z", "--stage", "--", path],
                    workspace,
                    env=clean_env,
                    capture=True,
                ).split("\0") if entry]
                if (len(entries) != 1 or not entries[0].startswith("160000 ")
                        or entries[0].partition("\t")[2] != path):
                    raise SonarError(f"declared submodule is not a direct root gitlink: {path}")
            runner_fn(
                [
                    "git", "--literal-pathspecs",
                    "-c", "protocol.file.allow=never",
                    "-c", "submodule.recurse=false",
                    "submodule", "update", "--init", "--checkout", "--jobs=4",
                    "--", *submodules,
                ],
                workspace,
                env=clean_env,
            )

    return "global.json"


def install_scanner_tool(workspace: Path, *, tool_parent: Path | None = None,
                         version: str = SONAR_SCANNER_VERSION,
                         nuget_config: Path = NUGET_CONFIG,
                         env: Mapping[str, str] | None = None,
                         runner_fn: Callable[..., str] = _default_run_subprocess) -> Path:
    """Install the exact pinned dotnet-sonarscanner into an isolated tool directory."""
    if not isinstance(version, str) or SDK_VERSION_RE.fullmatch(version) is None:
        raise SonarError(f"dotnet-sonarscanner version must be pinned to an exact version: {version!r}")
    parent = tool_parent or Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir())
    tool_dir = Path(tempfile.mkdtemp(prefix="hexalith-sonar-tool-", dir=parent))
    clean_env = scrub_child_env(env)
    runner_fn(
        [
            "dotnet", "tool", "install",
            "--tool-path", str(tool_dir),
            "dotnet-sonarscanner",
            "--version", version,
            "--configfile", str(nuget_config.resolve()),
        ],
        workspace,
        env=clean_env,
    )
    executable_name = "dotnet-sonarscanner.exe" if os.name == "nt" else "dotnet-sonarscanner"
    executable = tool_dir / executable_name
    if not executable.is_file() or executable.is_symlink():
        raise SonarError(f"installed dotnet-sonarscanner executable not found: {executable}")
    return executable


def sonar_api_get(url: str, token: str, *, timeout: float = 30.0,
                  urlopen_fn: Callable[..., Any] = urllib.request.urlopen) -> dict[str, Any]:
    """Query SonarQube Cloud Web API over HTTPS using Bearer token authentication."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise SonarError(f"SonarQube API URL must use HTTPS: {url!r}")
    if not token or any(ch in token for ch in ("\r", "\n", "\x00")):
        raise SonarError("SONAR_TOKEN is missing or invalid")
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "Hexalith-Builds-Sonar",
        },
        method="GET",
    )
    try:
        with urlopen_fn(request, timeout=timeout) as response:
            final_url = getattr(response, "url", url)
            if isinstance(final_url, str) and not final_url.startswith("https://"):
                raise SonarError(f"SonarQube API redirected to a non-HTTPS URL: {final_url!r}")
            raw = response.read()
    except urllib.error.HTTPError as error:
        raise SonarError(redact_secret(f"SonarQube API HTTP {error.code} for {parsed.path}", token)) from error
    except (urllib.error.URLError, OSError, TimeoutError) as error:
        raise SonarError(redact_secret(f"SonarQube API request failed for {parsed.path}: {error}", token)) from error
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError) as error:
        raise SonarError(f"SonarQube API returned malformed JSON for {parsed.path}: {error}") from error
    if not isinstance(payload, dict):
        raise SonarError(f"SonarQube API returned non-object JSON for {parsed.path}")
    return payload


def verify_auth_outputs(*, declared_organization: str, declared_project_key: str,
                        expected_scanner_region: str, auth_organization: str,
                        auth_project_key: str, auth_region: str) -> None:
    """Fail closed if OIDC auth outputs disagree with declared workflow inputs."""
    expected_org = validate_organization(declared_organization)
    expected_key = validate_project_key(declared_project_key)
    actual_org = (auth_organization or "").strip()
    actual_key = (auth_project_key or "").strip()
    actual_region = (auth_region or "").strip().lower()
    if actual_org != expected_org:
        raise SonarError(
            f"OIDC organization mismatch: declared {expected_org!r}, authenticated {actual_org!r}"
        )
    if actual_key != expected_key:
        raise SonarError(
            f"OIDC project-key mismatch: declared {expected_key!r}, authenticated {actual_key!r}"
        )
    if actual_region != expected_scanner_region:
        raise SonarError(
            f"OIDC sonar-region mismatch: expected {expected_scanner_region!r}, authenticated {actual_region!r}"
        )


def find_existing_main_analysis(*, base_url: str, project_key: str, sha: str, token: str,
                                api_get: Callable[..., dict[str, Any]] = sonar_api_get) -> dict[str, Any] | None:
    """Return an existing completed SonarQube Cloud analysis matching sha on main, if any."""
    expected_sha = validate_sha(sha)
    query = urllib.parse.urlencode({"project": project_key, "branch": "main", "ps": "100"})
    payload = api_get(f"{base_url}/api/project_analyses/search?{query}", token)
    analyses = payload.get("analyses")
    if not isinstance(analyses, list):
        raise SonarError("SonarQube project_analyses/search response missing analyses list")
    for item in analyses:
        if not isinstance(item, dict):
            continue
        revision = item.get("revision")
        if isinstance(revision, str) and revision.strip().lower() == expected_sha:
            return item
    return None


def fetch_analysis_metrics(*, base_url: str, project_key: str, analysis_id: str, token: str,
                           api_get: Callable[..., dict[str, Any]] = sonar_api_get) -> AnalysisMetrics:
    """Fetch quality gate status for an exact analysis ID and measured coverage on main."""
    gate_query = urllib.parse.urlencode({"analysisId": analysis_id})
    gate_payload = api_get(f"{base_url}/api/qualitygates/project_status?{gate_query}", token)
    project_status = gate_payload.get("projectStatus")
    if not isinstance(project_status, dict) or not isinstance(project_status.get("status"), str) or not project_status["status"]:
        raise SonarError("SonarQube qualitygates/project_status response missing projectStatus.status")
    quality_gate = project_status["status"].strip()

    measures_query = urllib.parse.urlencode({
        "component": project_key,
        "branch": "main",
        "metricKeys": "alert_status,coverage",
    })
    measures_payload = api_get(f"{base_url}/api/measures/component?{measures_query}", token)
    component = measures_payload.get("component")
    if not isinstance(component, dict) or not isinstance(component.get("measures"), list):
        raise SonarError("SonarQube measures/component response missing component.measures")
    coverage_value = None
    for measure in component["measures"]:
        if isinstance(measure, dict) and measure.get("metric") == "coverage":
            raw = measure.get("value")
            if isinstance(raw, str) and raw.strip():
                coverage_value = raw.strip()
                if not coverage_value.endswith("%"):
                    coverage_value = f"{coverage_value}%"
            break
    return AnalysisMetrics(quality_gate=quality_gate, coverage=coverage_value or "unavailable")


def run_preflight(*, declared_organization: str, declared_project_key: str,
                  sonar_region: str, sha: str, auth_organization: str,
                  auth_project_key: str, auth_region: str, token: str,
                  run_url: str = "", summary_path: Path | None = None,
                  api_get: Callable[..., dict[str, Any]] = sonar_api_get) -> PreflightDecision:
    """Verify OIDC outputs against declared inputs and deduplicate same-SHA retries."""
    if not token or not token.strip():
        raise SonarError("SONAR_TOKEN is required for preflight verification")
    region = resolve_region(sonar_region)
    expected_sha = validate_sha(sha)
    verify_auth_outputs(
        declared_organization=declared_organization,
        declared_project_key=declared_project_key,
        expected_scanner_region=region.scanner_region,
        auth_organization=auth_organization,
        auth_project_key=auth_project_key,
        auth_region=auth_region,
    )
    existing = find_existing_main_analysis(
        base_url=region.base_url,
        project_key=declared_project_key,
        sha=expected_sha,
        token=token,
        api_get=api_get,
    )
    if existing is None:
        return PreflightDecision(run=True, existing_analysis_id=None, reason="scan-required")

    analysis_id = str(existing.get("key") or "").strip() or "unknown"
    analysis_url = f"{region.base_url}/dashboard?{urllib.parse.urlencode({'id': declared_project_key})}"
    quality_gate = "unavailable"
    coverage = "unavailable"
    if analysis_id != "unknown":
        try:
            metrics = fetch_analysis_metrics(
                base_url=region.base_url,
                project_key=declared_project_key,
                analysis_id=analysis_id,
                token=token,
                api_get=api_get,
            )
            quality_gate = metrics.quality_gate
            coverage = metrics.coverage
        except SonarError:
            pass
    append_step_summary(
        _format_dedup_summary(
            organization=declared_organization,
            project_key=declared_project_key,
            sha=expected_sha,
            run_url=run_url,
            analysis_url=analysis_url,
            analysis_id=analysis_id,
            quality_gate=quality_gate,
            coverage=coverage,
        ),
        summary_path=summary_path,
    )
    return PreflightDecision(run=False, existing_analysis_id=analysis_id, reason="duplicate-sha")


def read_sonarcloud_properties(workspace: Path) -> list[tuple[str, str]]:
    """Read allowlisted analysis scope properties from optional .sonarcloud.properties."""
    path = workspace / ".sonarcloud.properties"
    if not path.exists():
        return []
    if path.is_symlink() or not path.is_file():
        raise SonarError(".sonarcloud.properties must be a regular file, not a symlink")
    properties: list[tuple[str, str]] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if key not in ALLOWED_SONARCLOUD_PROPERTIES:
            continue
        if "${{" in value or any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in value):
            raise SonarError(f"unsafe property value in .sonarcloud.properties for {key}")
        properties.append((key, value))
    return properties


def assert_no_token_in_sonarqube_conf(workspace: Path, token: str) -> None:
    """Fail closed if .sonarqube/conf/ contains any token bytes or sonar.token property."""
    conf_dir = workspace / ".sonarqube" / "conf"
    if conf_dir.is_symlink() or not conf_dir.is_dir():
        raise SonarError(f"expected SonarQube configuration directory at {conf_dir}")
    resolved_conf = conf_dir.resolve()
    if not resolved_conf.is_relative_to(workspace.resolve()):
        raise SonarError(".sonarqube/conf escapes workspace")

    forbidden_bytes: list[bytes] = []
    if token:
        raw_bytes = token.encode("utf-8")
        forbidden_bytes.extend((
            raw_bytes,
            base64.b64encode(raw_bytes),
            base64.b64encode(raw_bytes + b":"),
        ))

    for root_str, dirnames, filenames in os.walk(conf_dir, followlinks=False):
        root_path = Path(root_str)
        for name in dirnames:
            candidate = root_path / name
            if candidate.is_symlink():
                raise SonarError(f"symbolic link forbidden in .sonarqube/conf: {candidate.relative_to(workspace)}")
        for name in filenames:
            candidate = root_path / name
            if candidate.is_symlink():
                raise SonarError(f"symbolic link forbidden in .sonarqube/conf: {candidate.relative_to(workspace)}")
            data = candidate.read_bytes()
            for needle in forbidden_bytes:
                if needle and needle in data:
                    raise SonarError(
                        f"security violation: token bytes detected in {candidate.relative_to(workspace).as_posix()}"
                    )
            if name == "SonarQubeAnalysisConfig.xml":
                _assert_no_sensitive_properties_in_xml(candidate, data, workspace)


def _assert_no_sensitive_properties_in_xml(path: Path, data: bytes, workspace: Path) -> None:
    """Reject credential properties persisted in SonarQubeAnalysisConfig.xml."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        if b"sonar.token" in data.lower() or b"sonar.login" in data.lower():
            raise SonarError(
                f"security violation: credential property detected in {path.relative_to(workspace).as_posix()}"
            )
        return
    sensitive_names = frozenset(("sonar.token", "sonar.login", "sonar.password"))
    for element in root.iter():
        tag = element.tag.rsplit("}", 1)[-1]
        if tag == "Property":
            prop_name = (element.attrib.get("Name") or "").strip().lower()
            if prop_name in sensitive_names:
                raise SonarError(
                    f"security violation: {prop_name} property persisted in {path.relative_to(workspace).as_posix()}"
                )


def _prepare_coverage_dir(workspace: Path, coverage_rel_dir: str) -> Path:
    parts = coverage_rel_dir.split("/")
    if not coverage_rel_dir or coverage_rel_dir.startswith("/") or any(p in ("", ".", "..") for p in parts):
        raise SonarError(f"unsafe coverage directory: {coverage_rel_dir!r}")
    current = workspace
    for part in parts[:-1]:
        current = current / part
        if current.is_symlink() or (current.exists() and not current.is_dir()):
            raise SonarError(f"coverage parent must be a real directory: {current}")
        current.mkdir(exist_ok=True)
    target = current / parts[-1]
    if target.is_symlink():
        raise SonarError(f"coverage directory must not be a symlink: {target}")
    if target.exists():
        if not target.is_dir():
            raise SonarError(f"coverage directory path is not a directory: {target}")
        shutil.rmtree(target)
    target.mkdir()
    return target


def run_scanner_begin(workspace: Path, *, tool_path: Path, organization: str,
                      project_key: str, sonar_region: str, token: str,
                      coverage_rel_dir: str = DEFAULT_COVERAGE_REL_DIR,
                      env: Mapping[str, str] | None = None,
                      runner_fn: Callable[..., str] = _default_run_subprocess) -> str:
    """Invoke dotnet-sonarscanner begin with env-only token and verify token-free conf."""
    workspace = workspace.resolve()
    org = validate_organization(organization)
    key = validate_project_key(project_key)
    region = resolve_region(sonar_region)
    if not tool_path.is_file() or tool_path.is_symlink():
        raise SonarError(f"dotnet-sonarscanner tool does not exist: {tool_path}")

    _prepare_coverage_dir(workspace, coverage_rel_dir)

    arguments = [
        str(tool_path),
        "begin",
        f"/k:{key}",
        f"/o:{org}",
        f"/d:sonar.cs.cobertura.reportsPaths={coverage_rel_dir}/**/coverage.cobertura.xml",
        "/d:sonar.qualitygate.wait=false",
    ]
    if region.scanner_region:
        arguments.append(f"/d:sonar.region={region.scanner_region}")
    for prop_key, prop_value in read_sonarcloud_properties(workspace):
        arguments.append(f"/d:{prop_key}={prop_value}")

    if any("sonar.token" in arg.lower() or "sonar.login" in arg.lower() or token in arg for arg in arguments):
        raise SonarError("refusing to pass Sonar credentials on command-line arguments")

    sub_env = scanner_subprocess_env(token, env)
    runner_fn(arguments, workspace, env=sub_env, secret=token)
    assert_no_token_in_sonarqube_conf(workspace, token)
    return coverage_rel_dir


def sonar_build_flags(nuget_config: Path = NUGET_CONFIG) -> list[str]:
    """Return Release package-mode build flags for SonarQube analysis (NuGetAudit disabled)."""
    return [
        "-noAutoResponse",
        "-p:Configuration=Release",
        "-p:UseHexalithProjectReferences=false",
        "-p:ShouldUnsetParentConfigurationAndPlatform=false",
        "-p:NuGetAudit=false",
        f"-p:RestoreConfigFile={nuget_config.resolve()}",
    ]


def sonar_test_flags(runner: str, nuget_config: Path = NUGET_CONFIG) -> list[str]:
    """Adapt build flags for MTP vs VSTest test invocation."""
    flags = sonar_build_flags(nuget_config)
    if runner == "Microsoft.Testing.Platform":
        flags = [flag for flag in flags if flag != "-noAutoResponse"]
    return flags


def _discover_solution_projects(workspace: Path, solution: str, *, env: Mapping[str, str],
                                runner_fn: Callable[..., str]) -> tuple[str, ...]:
    solution_path = ci_pipeline.contained_path(workspace, solution, kind="solution")
    text = runner_fn(["dotnet", "sln", str(solution_path), "list"], workspace, env=env, capture=True)
    lines = text.strip().splitlines()
    if lines == ["No projects found in the solution."]:
        return ()
    if len(lines) < 2 or lines[0].strip() != "Project(s)" or set(lines[1].strip()) != {"-"}:
        raise SonarError("unsupported dotnet sln list output; project discovery failed")
    projects: list[str] = []
    for line in lines[2:]:
        rel = line.strip().replace("\\", "/")
        project = (solution_path.parent / rel).resolve()
        if not project.is_relative_to(workspace.resolve()) or not project.is_file() or project.suffix != ".csproj":
            raise SonarError(f"unsupported or missing solution project: {rel!r}")
        projects.append(project.relative_to(workspace.resolve()).as_posix())
    if len(projects) != len(set(projects)):
        raise SonarError("duplicate project in solution discovery")
    return tuple(sorted(projects))


def _evaluated_properties(workspace: Path, project: str, *, flags: list[str],
                          env: Mapping[str, str], runner_fn: Callable[..., str],
                          framework: str = "") -> dict[str, str]:
    properties = ci_pipeline.PROPERTIES
    arguments = [
        "dotnet", "msbuild", project, "-nologo", "-verbosity:quiet",
        "-getProperty:" + ",".join(properties), *flags,
    ]
    if framework:
        arguments.append(f"-p:TargetFramework={framework}")
    output = runner_fn(arguments, workspace, env=env, capture=True)
    try:
        values = json.loads(output)["Properties"]
        if not isinstance(values, dict) or any(not isinstance(values.get(k), str) for k in properties):
            raise ValueError("missing or non-string properties")
        for name in ("IsTestProject", "XunitTestProject"):
            if values[name].lower() not in ("", "true", "false"):
                raise ValueError(f"{name} must be true, false or empty")
        return values
    except (ValueError, KeyError, TypeError) as error:
        raise SonarError(f"{project}: invalid MSBuild discovery metadata: {error}") from error


def _discover_test_projects(workspace: Path, solution: str, *, flags: list[str],
                            env: Mapping[str, str], runner_fn: Callable[..., str]) -> tuple[str, ...]:
    tests: list[str] = []
    for project in _discover_solution_projects(workspace, solution, env=env, runner_fn=runner_fn):
        outer = _evaluated_properties(workspace, project, flags=flags, env=env, runner_fn=runner_fn)
        frameworks = ci_pipeline.target_frameworks(outer)
        if outer["IsCrossTargetingBuild"].lower() not in ("", "true", "false"):
            raise SonarError(f"{project}: invalid IsCrossTargetingBuild")
        if outer["IsCrossTargetingBuild"].lower() == "true" and not frameworks:
            raise SonarError(f"{project}: cross-targeting build has no TargetFrameworks")
        values = [_evaluated_properties(workspace, project, flags=flags, env=env, runner_fn=runner_fn, framework=fw)
                  for fw in frameworks]
        is_test_flags = [v["IsTestProject"].lower() == "true" for v in values]
        if is_test_flags and len(set(is_test_flags)) != 1:
            raise SonarError(f"{project}: IsTestProject differs across target frameworks")
        is_test = is_test_flags[0] if is_test_flags else outer["IsTestProject"].lower() == "true"
        if is_test:
            tests.append(project)
    return tuple(sorted(tests))


def _classify_unit_projects(workspace: Path, test_projects: tuple[str, ...], *,
                            repository: str) -> tuple[tuple[str, ...], dict[str, Any]]:
    ci_config_path = workspace / ".github/hexalith-ci.json"
    coverage_policy: dict[str, Any] = {}
    if ci_config_path.is_file() and not ci_config_path.is_symlink():
        document = load_config(ci_config_path, repository=repository)
        classified = ci_pipeline.classify_projects(test_projects, document, repository=repository)
        coverage_policy = document.get("tests", {}).get("reports", {}).get("coverage", {})
        return classified.unit, coverage_policy
    unit = []
    for project in sorted(test_projects):
        stem = Path(project).stem
        if "E2E" in stem or stem.endswith(("IntegrationTests", "Integration.Tests", "AppHost.Tests")):
            continue
        unit.append(project)
    return tuple(unit), coverage_policy


def _coverage_cli_options(directory: Path, *, runner: str, coverage_policy: Mapping[str, Any]) -> tuple[list[str], bool]:
    options = ["--results-directory", str(directory)]
    if coverage_policy.get("collector") == "coverlet-mtp":
        if runner != "Microsoft.Testing.Platform":
            raise SonarError("coverlet-mtp requires Microsoft.Testing.Platform")
        options.extend(("--coverlet", "--coverlet-output-format", "cobertura"))
        filters = coverage_policy.get("filters", {})
        for key, (_, switch) in COVERLET_FILTERS.items():
            for value in filters.get(key, []):
                options.extend((switch, value))
        if filters.get("skipAutoProps"):
            options.append("--coverlet-skip-auto-props")
        return options, True
    if runner == "Microsoft.Testing.Platform":
        options.extend((
            "--coverage",
            "--coverage-output-format", "cobertura",
            "--coverage-output", "coverage.cobertura.xml",
        ))
        return options, False
    options.extend(("--collect", "XPlat Code Coverage"))
    return options, False


def _collect_and_validate_cobertura(directory: Path, *, project: str, coverlet: bool) -> list[Path]:
    pattern = "coverage.cobertura*.xml" if coverlet else "coverage.cobertura.xml"
    found = sorted(directory.rglob(pattern))
    if not found:
        raise SonarError(f"{project}: missing required Cobertura coverage report in {directory}")
    if coverlet and len(found) > 1:
        raise SonarError(f"{project}: ambiguous Coverlet Cobertura reports in {directory}")
    validated: list[Path] = []
    resolved_dir = directory.resolve()
    for path in found:
        if any(parent.is_symlink() for parent in (path, *path.parents)) or not path.resolve().is_relative_to(resolved_dir):
            raise SonarError(f"{project}: coverage report escapes its fresh result directory: {path}")
        ci_reports.validate_cobertura(path)
        if coverlet:
            canonical = directory / "coverage.cobertura.xml"
            if path != canonical:
                path.rename(canonical)
                path = canonical
        validated.append(path)
    return validated


def find_valid_cobertura_reports(workspace: Path, coverage_rel_dir: str) -> list[Path]:
    """Locate and validate all Cobertura reports under the coverage directory."""
    coverage_dir = ci_pipeline.contained_path(workspace, coverage_rel_dir, kind="coverage directory")
    if coverage_dir.is_symlink() or not coverage_dir.is_dir():
        raise SonarError(f"missing coverage directory: {coverage_rel_dir}")
    reports = sorted(coverage_dir.rglob("coverage.cobertura.xml"))
    if not reports:
        raise SonarError(f"missing Cobertura coverage reports under {coverage_rel_dir}")
    resolved_dir = coverage_dir.resolve()
    for path in reports:
        if any(parent.is_symlink() for parent in (path, *path.parents)) or not path.resolve().is_relative_to(resolved_dir):
            raise SonarError(f"coverage report escapes coverage directory: {path}")
        ci_reports.validate_cobertura(path)
    return reports


def run_build_and_unit_coverage(workspace: Path, *, repository: str, solution: str,
                                coverage_rel_dir: str = DEFAULT_COVERAGE_REL_DIR,
                                job_timeout_minutes: float = DEFAULT_JOB_TIMEOUT_MINUTES,
                                nuget_config: Path = NUGET_CONFIG,
                                env: Mapping[str, str] | None = None,
                                runner_fn: Callable[..., str] = _default_run_subprocess) -> list[Path]:
    """Restore, build Release package-mode, and run unit tests with Cobertura coverage."""
    workspace = workspace.resolve()
    validate_solution_path(solution)
    timeout_minutes = validate_timeout_minutes(job_timeout_minutes)
    clean_env = scrub_child_env(env)

    # Confirm .sonarqube/conf exists and contains no sonar.token property even in tokenless step.
    assert_no_token_in_sonarqube_conf(workspace, "")

    flags = sonar_build_flags(nuget_config)
    sdk_solution = str(ci_pipeline.contained_path(workspace, solution, kind="solution"))
    runner_fn(["dotnet", "restore", sdk_solution, *flags], workspace, env=clean_env)
    runner_fn(["dotnet", "build", sdk_solution, "--no-restore", *flags], workspace, env=clean_env)

    test_projects = _discover_test_projects(workspace, solution, flags=flags, env=clean_env, runner_fn=runner_fn)
    unit_projects, coverage_policy = _classify_unit_projects(workspace, test_projects, repository=repository)
    if not unit_projects:
        raise SonarError("no unit test projects discovered for Cobertura coverage")

    runner = ci_pipeline.test_runner(workspace)
    coverage_root = ci_pipeline.contained_path(workspace, coverage_rel_dir, kind="coverage directory")
    if coverage_root.is_symlink() or not coverage_root.is_dir():
        raise SonarError(f"coverage directory does not exist: {coverage_rel_dir}")

    per_project_timeout = max(60.0, timeout_minutes * 60.0 - min(120.0, timeout_minutes * 60.0 * 0.05))
    collected: list[Path] = []
    t_flags = sonar_test_flags(runner, nuget_config)

    for project in sorted(unit_projects):
        outer = _evaluated_properties(workspace, project, flags=flags, env=clean_env, runner_fn=runner_fn)
        frameworks = ci_pipeline.target_frameworks(outer)
        targets = [_evaluated_properties(workspace, project, flags=flags, env=clean_env, runner_fn=runner_fn, framework=fw)
                   for fw in frameworks] or [outer]
        xunit = any(v["XunitTestProject"].lower() == "true" for v in targets)
        xunit_options = (
            ["--stop-on-fail", "off"] if (xunit and runner == "Microsoft.Testing.Platform")
            else (["--", "xUnit.StopOnFail=false"] if xunit else [])
        )
        selector = ["--project", project] if runner == "Microsoft.Testing.Platform" else [project]

        for framework in frameworks or [""]:
            identity = hashlib.sha256((project + "\0" + framework).encode("utf-8")).hexdigest()
            result_dir = coverage_root / identity
            result_dir.mkdir(exist_ok=True)
            cov_options, coverlet = _coverage_cli_options(result_dir, runner=runner, coverage_policy=coverage_policy)
            arguments = ["dotnet", "test", *selector, "--no-build", "--no-restore", *t_flags]
            if framework:
                arguments.extend(("--framework", framework))
            arguments.extend((*cov_options, *xunit_options))
            print(f"Sonar unit coverage: {project}" + (f" ({framework})" if framework else ""), flush=True)
            runner_fn(arguments, workspace, env=clean_env, timeout=per_project_timeout)
            collected.extend(_collect_and_validate_cobertura(result_dir, project=project, coverlet=coverlet))

    if not collected:
        raise SonarError("unit test execution produced no Cobertura coverage reports")
    return collected


def parse_report_task(workspace: Path, *, expected_project_key: str,
                      expected_base_url: str, expected_organization: str = "") -> ReportTask:
    """Parse and validate SonarScanner report-task.txt after end completes."""
    expected_key = validate_project_key(expected_project_key)
    expected_org = validate_organization(expected_organization) if expected_organization else ""
    candidates = (
        workspace / ".sonarqube" / "out" / ".sonar" / "report-task.txt",
        workspace / ".scannerwork" / "report-task.txt",
    )
    report_path = next((candidate for candidate in candidates if candidate.exists()), None)
    if report_path is None:
        raise SonarError("missing SonarScanner report-task.txt after scanner end")
    if report_path.is_symlink() or not report_path.is_file():
        raise SonarError(f"report-task.txt must be a regular file: {report_path}")
    if not report_path.resolve().is_relative_to(workspace.resolve()):
        raise SonarError("report-task.txt escapes workspace")

    values: dict[str, str] = {}
    for raw_line in report_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()

    if expected_org and "organization" in values and values["organization"] != expected_org:
        raise SonarError(
            f"report-task.txt organization mismatch: expected {expected_org!r}, got {values['organization']!r}"
        )
    project_key = values.get("projectKey", "")
    if project_key != expected_key:
        raise SonarError(
            f"report-task.txt projectKey mismatch: expected {expected_key!r}, got {project_key!r}"
        )
    ce_task_id = values.get("ceTaskId", "")
    if not ce_task_id or re.fullmatch(r"[A-Za-z0-9._-]+", ce_task_id) is None:
        raise SonarError(f"report-task.txt missing or invalid ceTaskId: {ce_task_id!r}")

    expected_host = urllib.parse.urlparse(expected_base_url).netloc.lower()
    allowed_api_hosts = {expected_host, f"api.{expected_host}"}
    server_url = values.get("serverUrl", expected_base_url)
    dashboard_url = values.get(
        "dashboardUrl",
        f"{expected_base_url}/dashboard?{urllib.parse.urlencode({'id': expected_key})}",
    )
    ce_task_url = values.get(
        "ceTaskUrl",
        f"{expected_base_url}/api/ce/task?{urllib.parse.urlencode({'id': ce_task_id})}",
    )
    for label, url, hosts in (
        ("serverUrl", server_url, {expected_host}),
        ("dashboardUrl", dashboard_url, {expected_host}),
        ("ceTaskUrl", ce_task_url, allowed_api_hosts),
    ):
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https" or parsed.netloc.lower() not in hosts:
            raise SonarError(f"report-task.txt {label} host mismatch: expected {expected_host!r}, got {url!r}")

    return ReportTask(
        project_key=project_key,
        ce_task_id=ce_task_id,
        dashboard_url=dashboard_url,
        server_url=server_url,
        ce_task_url=ce_task_url,
    )


def poll_ce_task(*, base_url: str, ce_task_id: str, expected_project_key: str, token: str,
                 timeout_seconds: float = DEFAULT_CE_TIMEOUT_SECONDS,
                 poll_interval_seconds: float = DEFAULT_CE_POLL_INTERVAL_SECONDS,
                 api_get: Callable[..., dict[str, Any]] = sonar_api_get,
                 sleep_fn: Callable[[float], None] = time.sleep,
                 monotonic_fn: Callable[[], float] = time.monotonic) -> CeResult:
    """Poll SonarQube Cloud Compute Engine task until terminal status or timeout."""
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise SonarError(f"CE timeout must be positive: {timeout_seconds!r}")
    if not math.isfinite(poll_interval_seconds) or poll_interval_seconds < 0:
        raise SonarError(f"CE poll interval must be non-negative: {poll_interval_seconds!r}")

    expected_key = validate_project_key(expected_project_key)
    query = urllib.parse.urlencode({"id": ce_task_id})
    url = f"{base_url}/api/ce/task?{query}"
    deadline = monotonic_fn() + timeout_seconds

    while True:
        payload = api_get(url, token)
        task = payload.get("task")
        if not isinstance(task, dict):
            raise SonarError("SonarQube ce/task response missing task object")
        component_key = task.get("componentKey")
        if component_key is not None and component_key != expected_key:
            raise SonarError(
                f"Compute Engine task componentKey mismatch: expected {expected_key!r}, got {component_key!r}"
            )
        status = str(task.get("status") or "").strip().upper()
        if status == "SUCCESS":
            analysis_id = str(task.get("analysisId") or "").strip()
            if not analysis_id:
                raise SonarError("Compute Engine task succeeded without an analysisId")
            return CeResult(task_id=ce_task_id, status=status, analysis_id=analysis_id)
        if status in ("FAILED", "CANCELED"):
            detail = str(task.get("errorMessage") or "").strip()
            suffix = f": {detail}" if detail else ""
            raise SonarError(f"Compute Engine task {ce_task_id} ended with status {status}{suffix}")
        if status not in ("PENDING", "IN_PROGRESS"):
            raise SonarError(f"unexpected Compute Engine task status for {ce_task_id}: {status!r}")
        remaining = deadline - monotonic_fn()
        if remaining <= 0:
            raise SonarError(
                f"Compute Engine task {ce_task_id} timed out after {timeout_seconds:g}s (last status: {status})"
            )
        sleep_fn(min(poll_interval_seconds, remaining))


def run_scanner_end(workspace: Path, *, tool_path: Path, organization: str,
                    project_key: str, sonar_region: str, sha: str, token: str,
                    coverage_rel_dir: str = DEFAULT_COVERAGE_REL_DIR,
                    run_url: str = "",
                    ce_timeout_seconds: float = DEFAULT_CE_TIMEOUT_SECONDS,
                    ce_poll_interval_seconds: float = DEFAULT_CE_POLL_INTERVAL_SECONDS,
                    summary_path: Path | None = None,
                    env: Mapping[str, str] | None = None,
                    runner_fn: Callable[..., str] = _default_run_subprocess,
                    api_get: Callable[..., dict[str, Any]] = sonar_api_get,
                    sleep_fn: Callable[[float], None] = time.sleep,
                    monotonic_fn: Callable[[], float] = time.monotonic) -> AnalysisOutcome:
    """Finish scan, poll Compute Engine, fetch metrics, write summary, exit 0 even on red gate."""
    workspace = workspace.resolve()
    org = validate_organization(organization)
    key = validate_project_key(project_key)
    region = resolve_region(sonar_region)
    expected_sha = validate_sha(sha)
    if not tool_path.is_file() or tool_path.is_symlink():
        raise SonarError(f"dotnet-sonarscanner tool does not exist: {tool_path}")

    # Require validated Cobertura report(s) before submitting analysis.
    find_valid_cobertura_reports(workspace, coverage_rel_dir)

    arguments = [str(tool_path), "end"]
    sub_env = scanner_subprocess_env(token, env)
    runner_fn(arguments, workspace, env=sub_env, secret=token)

    report = parse_report_task(
        workspace,
        expected_project_key=key,
        expected_base_url=region.base_url,
        expected_organization=org,
    )
    ce_result = poll_ce_task(
        base_url=region.base_url,
        ce_task_id=report.ce_task_id,
        expected_project_key=key,
        token=token,
        timeout_seconds=ce_timeout_seconds,
        poll_interval_seconds=ce_poll_interval_seconds,
        api_get=api_get,
        sleep_fn=sleep_fn,
        monotonic_fn=monotonic_fn,
    )
    metrics = fetch_analysis_metrics(
        base_url=region.base_url,
        project_key=key,
        analysis_id=ce_result.analysis_id,
        token=token,
        api_get=api_get,
    )
    outcome = AnalysisOutcome(
        source_sha=expected_sha,
        run_url=run_url,
        analysis_url=report.dashboard_url,
        analysis_id=ce_result.analysis_id,
        ce_task_id=report.ce_task_id,
        quality_gate=metrics.quality_gate,
        coverage=metrics.coverage,
    )
    append_step_summary(_format_completed_summary(outcome, organization=org, project_key=key), summary_path=summary_path)
    print(
        json.dumps({
            "status": "completed",
            "sourceSha": outcome.source_sha,
            "runUrl": outcome.run_url,
            "analysisUrl": outcome.analysis_url,
            "analysisId": outcome.analysis_id,
            "ceTaskId": outcome.ce_task_id,
            "qualityGate": outcome.quality_gate,
            "coverage": outcome.coverage,
        }, sort_keys=True),
        flush=True,
    )
    return outcome


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--phase",
        default=os.environ.get("SONAR_PHASE", ""),
        choices=("gate", "prepare", "install-tool", "preflight", "begin", "build-and-test", "end"),
    )
    parser.add_argument("--workspace", type=Path, default=Path(os.environ.get("GITHUB_WORKSPACE", ".")))
    args = parser.parse_args(argv)

    try:
        if sys.version_info < (3, 12):
            raise SonarError("Python 3.12 or later is required")

        env = os.environ
        phase = args.phase
        workspace = args.workspace.resolve()

        if phase == "gate":
            decision = evaluate_gate(
                repository=env.get("SONAR_REPOSITORY", ""),
                event_name=env.get("SONAR_EVENT_NAME", ""),
                ref=env.get("SONAR_REF", ""),
                sha=env.get("SONAR_SHA", ""),
                is_fork=env.get("SONAR_IS_FORK", "false"),
                enabled=env.get("SONAR_ENABLED", "true"),
                module_root=env.get("SONAR_MODULE_ROOT", ""),
                organization=env.get("SONAR_ORGANIZATION", ""),
                project_key=env.get("SONAR_PROJECT_KEY", ""),
                solution=env.get("SONAR_SOLUTION", ""),
                sonar_region=env.get("SONAR_REGION_INPUT", ""),
                job_timeout_minutes=env.get("SONAR_JOB_TIMEOUT_MINUTES", str(DEFAULT_JOB_TIMEOUT_MINUTES)),
                run_url=env.get("SONAR_RUN_URL", ""),
            )
            publish_outputs({
                "run": "true" if decision.run else "false",
                "auth-region": decision.auth_region,
            })
            return 0

        if phase == "prepare":
            global_json = prepare_workspace(
                workspace,
                repository=env.get("SONAR_REPOSITORY", ""),
                solution=env.get("SONAR_SOLUTION", ""),
                sha=env.get("SONAR_SHA", ""),
            )
            publish_outputs({"global-json": global_json})
            return 0

        if phase == "install-tool":
            tool_path = install_scanner_tool(workspace)
            publish_outputs({"tool-path": str(tool_path)})
            return 0

        if phase == "preflight":
            decision = run_preflight(
                declared_organization=env.get("SONAR_ORGANIZATION", ""),
                declared_project_key=env.get("SONAR_PROJECT_KEY", ""),
                sonar_region=env.get("SONAR_REGION_INPUT", ""),
                sha=env.get("SONAR_SHA", ""),
                auth_organization=env.get("SONAR_AUTH_ORGANIZATION", ""),
                auth_project_key=env.get("SONAR_AUTH_PROJECT_KEY", ""),
                auth_region=env.get("SONAR_AUTH_REGION", ""),
                token=env.get("SONAR_TOKEN", ""),
                run_url=env.get("SONAR_RUN_URL", ""),
            )
            publish_outputs({"run": "true" if decision.run else "false"})
            return 0

        if phase == "begin":
            coverage_dir = run_scanner_begin(
                workspace,
                tool_path=Path(env.get("SONAR_TOOL_PATH", "")),
                organization=env.get("SONAR_ORGANIZATION", ""),
                project_key=env.get("SONAR_PROJECT_KEY", ""),
                sonar_region=env.get("SONAR_REGION_INPUT", ""),
                token=env.get("SONAR_TOKEN", ""),
            )
            publish_outputs({"coverage-dir": coverage_dir})
            return 0

        if phase == "build-and-test":
            run_build_and_unit_coverage(
                workspace,
                repository=env.get("SONAR_REPOSITORY", ""),
                solution=env.get("SONAR_SOLUTION", ""),
                coverage_rel_dir=env.get("SONAR_COVERAGE_DIR", DEFAULT_COVERAGE_REL_DIR),
                job_timeout_minutes=validate_timeout_minutes(
                    env.get("SONAR_JOB_TIMEOUT_MINUTES", str(DEFAULT_JOB_TIMEOUT_MINUTES))
                ),
            )
            return 0

        if phase == "end":
            run_scanner_end(
                workspace,
                tool_path=Path(env.get("SONAR_TOOL_PATH", "")),
                organization=env.get("SONAR_ORGANIZATION", ""),
                project_key=env.get("SONAR_PROJECT_KEY", ""),
                sonar_region=env.get("SONAR_REGION_INPUT", ""),
                sha=env.get("SONAR_SHA", ""),
                token=env.get("SONAR_TOKEN", ""),
                coverage_rel_dir=env.get("SONAR_COVERAGE_DIR", DEFAULT_COVERAGE_REL_DIR),
                run_url=env.get("SONAR_RUN_URL", ""),
                ce_timeout_seconds=_positive_seconds(
                    env.get("SONAR_CE_TIMEOUT_SECONDS"),
                    DEFAULT_CE_TIMEOUT_SECONDS,
                    "SONAR_CE_TIMEOUT_SECONDS",
                ),
                ce_poll_interval_seconds=_positive_seconds(
                    env.get("SONAR_CE_POLL_INTERVAL_SECONDS"),
                    DEFAULT_CE_POLL_INTERVAL_SECONDS,
                    "SONAR_CE_POLL_INTERVAL_SECONDS",
                ),
            )
            return 0

        raise SonarError(f"unsupported Sonar phase: {phase!r}")
    except ConfigError as error:
        print(redact_secret(str(error), os.environ.get("SONAR_TOKEN", "")), file=sys.stderr)
        return getattr(error, "returncode", 1)


if __name__ == "__main__":
    raise SystemExit(main())
