"""Disposable, integrity-locked tools; no module configuration is loaded."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

from expected_state import ExpectedStateError


SOURCE = Path(__file__).resolve().parents[1] / "guard"
TIMEOUT = 180
MAX_YAML_OUTPUT = 4 * 1024 * 1024
MANIFEST_NAME = ".hexalith-guard-manifest.json"
CACHE_ENV = "HEXALITH_GUARD_TOOL_CACHE"
NO_CACHE_ENV = "HEXALITH_CHECK_NO_TOOL_CACHE"
REQUIRED_CACHED_FILES = (
    "package.json",
    "package-lock.json",
    "node_modules/@commitlint/cli/cli.js",
    "node_modules/js-yaml/bin/js-yaml.mjs",
)


def tool_environment(directory: Path, *, tools_directory: Path | None = None) -> dict[str, str]:
    """Whitelist platform settings; exclude tokens and npm/Node/Git injection."""
    environment = {key: value for key, value in os.environ.items()
                   if key in {"PATH", "SystemRoot", "WINDIR", "TMPDIR", "TMP", "TEMP",
                              "LANG", "LC_ALL", "LC_CTYPE", "SSL_CERT_FILE", "SSL_CERT_DIR"}}
    home = directory / "home"
    home.mkdir(exist_ok=True)
    config = directory / "npm-user-config"
    config.write_text("", encoding="utf-8")
    environment.update(HOME=str(home), USERPROFILE=str(home), XDG_CONFIG_HOME=str(home),
        NPM_CONFIG_USERCONFIG=str(config), NPM_CONFIG_GLOBALCONFIG=os.devnull,
        NPM_CONFIG_CACHE=str(directory / "npm-cache"), NPM_CONFIG_AUDIT="false",
        NPM_CONFIG_FUND="false", NPM_CONFIG_REGISTRY="https://registry.npmjs.org/",
        NPM_CONFIG_IGNORE_SCRIPTS="true", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0", HEXALITH_GUARD_TOOLS=str(tools_directory or directory),
        HEXALITH_GUARD_PYTHON=sys.executable, NO_COLOR="1")
    return environment


def _sha256_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _lock_key() -> tuple[str, str, str]:
    pkg = hashlib.sha256((SOURCE / "package.json").read_bytes()).hexdigest()
    lock = hashlib.sha256((SOURCE / "package-lock.json").read_bytes()).hexdigest()
    combined = hashlib.sha256((pkg + "\0" + lock).encode("ascii")).hexdigest()
    return combined, pkg, lock


def _is_private_owned_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    if os.name != "nt":
        if info.st_uid != os.getuid() or (info.st_mode & 0o077) != 0:
            return False
    return True


def _inventory(root: Path) -> tuple[dict[str, str], dict[str, str]] | None:
    """Walk an installed guard tool tree, returning regular-file SHA-256 and safe symlinks."""
    resolved_root = root.resolve()
    files: dict[str, str] = {}
    symlinks: dict[str, str] = {}
    for base, dirs, names in os.walk(root, followlinks=False):
        base_path = Path(base)
        rel_base = base_path.relative_to(root)
        for dirname in list(dirs):
            candidate = base_path / dirname
            if candidate.is_symlink():
                return None
        for filename in names:
            rel_path = (rel_base / filename).as_posix()
            if rel_path == MANIFEST_NAME:
                continue
            candidate = base_path / filename
            try:
                info = candidate.lstat()
            except OSError:
                return None
            if stat.S_ISLNK(info.st_mode):
                target = os.readlink(candidate)
                if Path(target).is_absolute():
                    return None
                try:
                    resolved = (candidate.parent / target).resolve(strict=True)
                except OSError:
                    return None
                if not resolved.is_relative_to(resolved_root) or not resolved.is_file():
                    return None
                symlinks[rel_path] = target
            elif stat.S_ISREG(info.st_mode):
                try:
                    files[rel_path] = _sha256_file(candidate)
                except OSError:
                    return None
            else:
                return None
    return files, symlinks


def _verify_cached_dir(entry_dir: Path, lock_key: str, pkg_sha: str, lock_sha: str) -> bool:
    """Verify ownership, permissions, symlink containment and every file SHA-256."""
    if not _is_private_owned_dir(entry_dir):
        return False
    manifest_path = entry_dir / MANIFEST_NAME
    try:
        info = manifest_path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return False
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return False
    if (not isinstance(manifest, dict) or manifest.get("schema") != 1
            or manifest.get("lockSha256") != lock_key):
        return False
    expected_files = manifest.get("files")
    expected_symlinks = manifest.get("symlinks")
    if (not isinstance(expected_files, dict) or not isinstance(expected_symlinks, dict)
            or expected_files.get("package.json") != pkg_sha
            or expected_files.get("package-lock.json") != lock_sha):
        return False
    if any(required not in expected_files for required in REQUIRED_CACHED_FILES):
        return False
    observed = _inventory(entry_dir)
    if observed is None:
        return False
    files, symlinks = observed
    return files == expected_files and symlinks == expected_symlinks


def _default_cache_root() -> Path:
    configured = os.environ.get(CACHE_ENV, "").strip()
    if configured:
        return Path(configured)
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    return base / "hexalith-builds" / "guard-tools"


def _prepare_cache_root(cache_root: Path, module_root: Path | None) -> Path | None:
    if not cache_root.is_absolute():
        return None
    try:
        probe = cache_root
        while not probe.exists():
            if probe.is_symlink() or probe == probe.parent:
                return None
            probe = probe.parent
        for part in (probe, *probe.parents):
            if part.is_symlink():
                return None
        cache_root.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            cache_root.chmod(0o700)
        resolved = cache_root.resolve(strict=True)
        if module_root is not None and resolved.is_relative_to(module_root.resolve()):
            return None
        if not _is_private_owned_dir(resolved):
            return None
        return resolved
    except OSError:
        return None


class Tools:
    """Install once after ownership comparison and share parser/commitlint."""

    def __init__(self, directory: str | Path):
        self.directory = Path(directory)
        self.scratch_directory = self.directory
        try:
            self.environment = tool_environment(self.directory)
            for filename in ("package.json", "package-lock.json"):
                shutil.copyfile(SOURCE / filename, self.directory / filename)
        except (OSError, UnicodeError) as error:
            raise ExpectedStateError("trusted guard tool preparation failed") from error
        self._run(["npm", "ci", "--ignore-scripts"], "npm locked installation")
        self._run(["npm", "audit", "signatures"], "npm signature verification")

    @classmethod
    def _from_verified_dir(cls, tools_dir: Path, scratch_dir: Path) -> Tools:
        instance = cls.__new__(cls)
        instance.directory = tools_dir
        instance.scratch_directory = scratch_dir
        try:
            instance.environment = tool_environment(scratch_dir, tools_directory=tools_dir)
        except (OSError, UnicodeError) as error:
            raise ExpectedStateError("trusted guard tool preparation failed") from error
        return instance

    def _has_real_batch_runtime(self) -> bool:
        return ((self.directory / "node_modules/@commitlint/lint/package.json").is_file()
                and (self.directory / "node_modules/js-yaml/package.json").is_file()
                and (SOURCE / "guard_batch.mjs").is_file())

    def _process(self, arguments, operation, payload=None, *, output_limit=None):
        scratch = getattr(self, "scratch_directory", self.directory)
        try:
            if output_limit is not None:
                # Alias expansion must not become an unbounded Python capture.
                # Spool output outside the module, then read only the allowed bytes.
                with tempfile.TemporaryFile(dir=scratch) as output:
                    result = subprocess.run(arguments, cwd=self.directory, env=self.environment,
                        input=payload, text=True, encoding="utf-8", errors="strict",
                        stdout=output, stderr=subprocess.PIPE, check=False, timeout=TIMEOUT)
                    output.seek(0)
                    data = output.read(output_limit + 1)
                if len(data) > output_limit:
                    raise ExpectedStateError("trusted guard YAML parser output exceeds size limit")
                result.stdout = data.decode("utf-8")
                return result
            return subprocess.run(arguments, cwd=self.directory, env=self.environment,
                input=payload, text=True, encoding="utf-8", errors="strict",
                capture_output=True, check=False, timeout=TIMEOUT)
        except (OSError, UnicodeError, subprocess.TimeoutExpired) as error:
            raise ExpectedStateError("trusted guard tool failed: " + operation) from error

    def _run(self, arguments, operation, payload=None, **limits):
        result = self._process(arguments, operation, payload, **limits)
        if result.returncode:
            raise ExpectedStateError("trusted guard tool failed: " + operation)
        return result.stdout

    def parse_yaml(self, text: str):
        output = self._run(["node", str(self.directory / "node_modules/js-yaml/bin/js-yaml.mjs")],
                           "YAML parser", "# guard YAML input\n" + text, output_limit=MAX_YAML_OUTPUT)
        try:
            document = json.loads(output)
        except ValueError as error:
            raise ExpectedStateError("trusted guard YAML parser returned invalid or multiple documents") from error
        if not isinstance(document, dict):
            raise ExpectedStateError("custom action YAML requires one mapping document")
        return document

    def parse_yaml_batch(self, texts: list[str]) -> list[tuple[bool, object]]:
        """Parse multiple action YAMLs in one Node process when real tools are installed."""
        if len(texts) <= 1 or not self._has_real_batch_runtime():
            outcomes: list[tuple[bool, object]] = []
            for text in texts:
                try:
                    outcomes.append((True, self.parse_yaml(text)))
                except ExpectedStateError as error:
                    outcomes.append((False, error))
            return outcomes
        payload = json.dumps({"mode": "parse-yaml", "documents": texts, "maxOutputBytes": MAX_YAML_OUTPUT})
        output = self._run(["node", str(SOURCE / "guard_batch.mjs")], "YAML parser", payload,
                           output_limit=MAX_YAML_OUTPUT * len(texts) + 65536)
        try:
            entries = json.loads(output)["results"]
            if not isinstance(entries, list) or len(entries) != len(texts):
                raise ValueError("mismatched batch YAML result count")
        except (ValueError, KeyError, TypeError) as error:
            raise ExpectedStateError("trusted guard YAML parser returned invalid or multiple documents") from error
        outcomes = []
        for entry in entries:
            if entry.get("ok") and isinstance(entry.get("document"), dict):
                outcomes.append((True, entry["document"]))
            elif entry.get("reason") == "output_limit":
                outcomes.append((False, ExpectedStateError("trusted guard YAML parser output exceeds size limit")))
            elif entry.get("reason") == "not_mapping":
                outcomes.append((False, ExpectedStateError("custom action YAML requires one mapping document")))
            else:
                outcomes.append((False, ExpectedStateError("trusted guard tool failed: YAML parser")))
        return outcomes

    def lint_message(self, message: str, identity: str) -> None:
        result = self._process(["node", str(self.directory / "node_modules/@commitlint/cli/cli.js"),
            "--config", str(SOURCE / "commitlint.config.mjs"), "--color=false"], "commitlint", message)
        if result.returncode:
            rules = sorted(set(re.findall(r"\[([a-z][a-z0-9-]+)\]", result.stdout + result.stderr)))
            raise ExpectedStateError(identity + ": commitlint " + (", ".join(rules) if rules else "tool failed"))

    def lint_messages(self, items: list[tuple[str, str]]) -> None:
        """Lint all commits and optional PR title in a single Node process when available."""
        if not items:
            return
        if not self._has_real_batch_runtime():
            for message, identity in items:
                self.lint_message(message, identity)
            return
        payload = json.dumps({"mode": "lint-messages",
                              "items": [{"message": message, "identity": identity} for message, identity in items]})
        output = self._run(["node", str(SOURCE / "guard_batch.mjs")], "commitlint", payload)
        try:
            outcomes = json.loads(output)["outcomes"]
            if not isinstance(outcomes, list) or len(outcomes) != len(items):
                raise ValueError("mismatched commitlint batch result count")
        except (ValueError, KeyError, TypeError) as error:
            raise ExpectedStateError("trusted guard tool failed: commitlint") from error
        for (_, identity), outcome in zip(items, outcomes):
            if not outcome.get("valid"):
                rules = sorted(set(str(rule) for rule in outcome.get("rules", []) if rule))
                raise ExpectedStateError(identity + ": commitlint " + (", ".join(rules) if rules else "tool failed"))


def local_tool_factory(*, module_root: Path | None = None, cache_dir: Path | None = None,
                       use_cache: bool = True):
    """Return a tool factory using a SHA-256-verified user-private cache for local runs."""
    disabled = os.environ.get(NO_CACHE_ENV, "").strip().lower() in {"1", "true", "yes"}
    if not use_cache or disabled:
        return Tools

    def factory(directory: Path) -> Tools:
        scratch = Path(directory)
        try:
            lock_key, pkg_sha, lock_sha = _lock_key()
        except OSError:
            return Tools(scratch)
        root = _prepare_cache_root(cache_dir or _default_cache_root(), module_root)
        if root is None:
            return Tools(scratch)
        entry_dir = root / lock_key
        if _verify_cached_dir(entry_dir, lock_key, pkg_sha, lock_sha):
            return Tools._from_verified_dir(entry_dir, scratch)
        staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=root))
        try:
            if os.name != "nt":
                staging.chmod(0o700)
            installed = Tools(staging)
            # Fake npm shims in tests do not populate node_modules; reuse scratch without caching.
            if not all((staging / required).is_file() for required in REQUIRED_CACHED_FILES):
                shutil.rmtree(staging, ignore_errors=True)
                shutil.copyfile(SOURCE / "package.json", scratch / "package.json")
                shutil.copyfile(SOURCE / "package-lock.json", scratch / "package-lock.json")
                return Tools._from_verified_dir(scratch, scratch)
            for transient in ("home", "npm-user-config", "npm-cache"):
                target = staging / transient
                if target.is_dir():
                    shutil.rmtree(target)
                elif target.exists() or target.is_symlink():
                    target.unlink()
            observed = _inventory(staging)
            if observed is None:
                return installed
            files, symlinks = observed
            manifest = {"schema": 1, "lockSha256": lock_key, "files": files, "symlinks": symlinks}
            manifest_path = staging / MANIFEST_NAME
            manifest_path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
            if os.name != "nt":
                manifest_path.chmod(0o600)
            try:
                os.rename(staging, entry_dir)
                staging = None
            except OSError:
                if _verify_cached_dir(entry_dir, lock_key, pkg_sha, lock_sha):
                    shutil.rmtree(staging, ignore_errors=True)
                    staging = None
                else:
                    stale = root / (".stale-" + next(tempfile._get_candidate_names()))
                    try:
                        os.rename(entry_dir, stale)
                    except OSError:
                        stale = None
                    try:
                        os.rename(staging, entry_dir)
                        staging = None
                    except OSError:
                        pass
                    if stale is not None:
                        shutil.rmtree(stale, ignore_errors=True)
            if staging is None and _verify_cached_dir(entry_dir, lock_key, pkg_sha, lock_sha):
                return Tools._from_verified_dir(entry_dir, scratch)
            return Tools._from_verified_dir(staging, scratch) if staging is not None else Tools(scratch)
        except BaseException:
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)
            raise

    return factory
