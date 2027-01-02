"""Read accepted delivered Git trees and compare the owned perimeter.

The workflow repository identity is the only selector for the fixed anonymous
remote. Neither module configuration nor a downloaded action directory supplies
an executable Git repository, a remote override, or an ownership path list.
"""

from __future__ import annotations

from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
import difflib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_config import BUILDS_REPOSITORY, ConfigError, load_config
import maintainer_approvals
import perimeter
import perimeter_config


OWNERSHIP_MESSAGE = "CI/CD is owned by Hexalith.CiCd. Fix the product code, not the pipeline."
CICD_REMOTE = "https://github.com/Hexalith/Hexalith.CiCd.git"
BUILDS_REMOTE = "https://github.com/Hexalith/Hexalith.Builds.git"
SHA = re.compile(r"[0-9a-f]{40}\Z")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
SAMPLE_ROOT = "Samples/Hexalith.Sample"
MAX_DOCUMENT_BYTES = 4 * 1024 * 1024
GIT_NULL = "/dev/null"


def escaped(value: object) -> str:
    """Keep untrusted diagnostics on one printable, non-command log line."""
    return "".join(f"\\u{ord(char):04x}" if ord(char) < 32 or 127 <= ord(char) <= 159
                   or char in "\u2028\u2029" or 0xd800 <= ord(char) <= 0xdfff else char
                   for char in str(value))


class ExpectedStateError(ValueError):
    """Expected state is unavailable or owned content is different."""

    def __init__(self, *diagnostics: object):
        self.diagnostics = tuple(escaped(line) for line in diagnostics)
        super().__init__("\n".join((*('guard: ' + line for line in self.diagnostics), OWNERSHIP_MESSAGE)))


class Git(perimeter.Git):
    """Perimeter Git with anonymous, non-executing object/transport settings."""

    def __init__(self, repository: str | Path):
        super().__init__(repository)
        # A whitelist also excludes caller tokens with nonstandard names,
        # inherited Git config, URL rewrites, askpass, and credential headers.
        self.environment = {key: value for key, value in os.environ.items()
                            if key in {"PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TMPDIR", "TMP", "TEMP",
                                       "LANG", "LC_ALL", "LC_CTYPE", "SSL_CERT_FILE", "SSL_CERT_DIR"}}
        self.environment.update(HOME=GIT_NULL, XDG_CONFIG_HOME=GIT_NULL,
            GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=GIT_NULL, GIT_TERMINAL_PROMPT="0",
            GIT_ASKPASS="/bin/false", SSH_ASKPASS="/bin/false", GIT_LFS_SKIP_SMUDGE="1",
            GIT_NO_REPLACE_OBJECTS="1", GIT_LITERAL_PATHSPECS="1")

    def _git_command(self, *arguments: str) -> list[str]:
        return ["git", "-c", "core.hooksPath=" + GIT_NULL,
            "-c", "credential.helper=", "-c", "http.extraHeader=",
            "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
            "-c", "protocol.file.allow=never", "-c", "protocol.ext.allow=never",
            "-c", "submodule.recurse=false", "-c", "fetch.recurseSubmodules=false",
            "-c", "filter.lfs.smudge=", "-c", "filter.lfs.process=", "-c", "filter.lfs.required=false",
            "-c", "index.sparse=false", "-C", str(self.root), *arguments]

    def _command_error(self, operation: str, stderr: bytes) -> Exception:
        # Git stderr may include credentials, server commands, or authored
        # config. A fixed operation diagnostic is sufficient and safe.
        return ExpectedStateError("Git object/anonymous source operation failed: " + operation)

    def run(self, *arguments: str, data: bytes | None = None,
            environment: dict[str, str] | None = None, check: bool = True) -> bytes:
        if environment is not None:
            raise ExpectedStateError("Git environment overrides are unavailable in read-only comparison")
        result = subprocess.run(self._git_command(*arguments),
            input=data, capture_output=True, env=self.environment, check=False)
        if result.returncode and check:
            raise self._command_error(arguments[0], result.stderr)
        return result.stdout if check or result.returncode == 0 else b""

    def prefetch_blobs(self, oids: Iterable[str]) -> None:
        """Fetch multiple missing blobs from a promisor remote in one HTTPS round-trip."""
        unique = list(dict.fromkeys(oids))
        if len(unique) <= 1 or type(self).blob is not perimeter.Git.blob:
            return
        if self.run("config", "--local", "--get", "remote.origin.promisor", check=False).strip() != b"true":
            return
        if any(not oid or any(char in oid for char in "\r\n \t\0") for oid in unique):
            return
        self.run("-c", "fetch.negotiationAlgorithm=noop", "fetch", "origin", "--no-tags",
                 "--no-write-fetch-head", "--recurse-submodules=no", "--stdin",
                 data=("\n".join(unique) + "\n").encode("ascii"), check=False)


class AnonymousTransport:
    """Fixed production remotes; tests may inject a transport as Python data."""

    def clone(self, directory: Path, branch: str) -> Git:
        Git(directory.parent).run("clone", "--depth=1", "--filter=blob:none", "--sparse",
            "--no-checkout", "--single-branch", "--no-tags", "--template=", "--branch", branch,
            CICD_REMOTE, str(directory))
        return Git(directory)

    def deepen(self, git: Git, branch: str) -> None:
        git.run("fetch", "--unshallow", "--filter=blob:none", "--no-tags", "--no-recurse-submodules", CICD_REMOTE,
                "+refs/heads/" + branch + ":refs/remotes/origin/" + branch)

    def builds(self, directory: Path, tags: tuple[str, ...]) -> Git:
        directory.mkdir()
        git = Git(directory)
        git.run("init", "--bare", "--template=")
        git.run("fetch", "--depth=1", "--filter=tree:0", "--no-tags", "--no-recurse-submodules", BUILDS_REMOTE,
                *("+refs/tags/" + tag + ":refs/tags/" + tag for tag in tags))
        return git


def validate_context(repository: str, module_root: str = "", expected_source: str = "") -> None:
    if not isinstance(repository, str) or not REPOSITORY.fullmatch(repository):
        raise ExpectedStateError("invalid trusted repository identity")
    if (module_root or expected_source) and repository != BUILDS_REPOSITORY:
        raise ExpectedStateError("module-root and expected-source are test-only Builds inputs")
    if expected_source and not module_root:
        raise ExpectedStateError("expected-source requires module-root")
    if module_root and not expected_source:
        raise ExpectedStateError("a sample comparison requires both module-root and expected-source")
    if module_root and (module_root != SAMPLE_ROOT or expected_source != SAMPLE_ROOT + "/expected-source"):
        raise ExpectedStateError("unsafe or unsupported Builds sample fixture pair")


def load_ci(snapshot: perimeter.Snapshot, *, repository: str, module_root: str = "") -> dict:
    """Give the sole CI loader a private file materialized from a pinned blob."""
    path = ".github/hexalith-ci.json"
    logical = (module_root + "/" if module_root else "") + path
    item = snapshot.items.get(path)
    if item is None or item.mode not in {"100644", "100755"}:
        raise ConfigError(logical + ": committed regular configuration is unavailable")
    with tempfile.TemporaryDirectory(prefix="hexalith-guard-config-") as directory:
        source = Path(directory) / "hexalith-ci.json"
        source.write_bytes(snapshot.read(path))
        try:
            return load_config(source, repository=repository, module_root=module_root)
        except ConfigError as error:
            raise ConfigError(str(error).replace(str(source), logical)) from error


def tree_snapshot(git: Git, ref: str = "HEAD") -> perimeter.Snapshot:
    """Pin a Git tree explicitly; the perimeter library's index mode is unused."""
    if ref == "index":
        raise ExpectedStateError("guard comparison requires a committed Git tree, not the index")
    tree = git.run("rev-parse", "--verify", "--end-of-options", ref + "^{tree}").decode().strip()
    return git.snapshot(tree)


@dataclass(frozen=True)
class Comparison:
    """Pinned read-only result; diagnostics are materialized before cleanup."""

    drift: tuple[perimeter.Drift, ...]
    actual: perimeter.Snapshot
    workspace: perimeter.Snapshot
    document: dict
    rendered_root: str
    delivered_sha: str
    report: tuple[str, ...]
    approved_revisions: frozenset[str] = frozenset()

    def diagnostics(self) -> tuple[str, ...]:
        return self.report

    def require_clean(self) -> None:
        if self.drift:
            raise ExpectedStateError(*self.report)


def _report(drift, actual, expected, document, rendered_root, builds):
    lines = []
    for difference in drift:
        path = difference.path
        item = actual.items.get(path)
        source = rendered_root + "/" + path
        wanted = expected.items.get(source)
        description = f"{json.dumps(path, ensure_ascii=True)} [{difference.kind}]: {difference.reason}"
        if difference.reason == "mode":
            description += f" (actual {item.mode}, expected {wanted.mode})"
        elif difference.reason == "gitlink":
            entry = next(entry for entry in document["entries"]
                         if entry["kind"] == "gitlink" and entry["path"] == path)
            oid = builds.run("rev-parse", "--verify", f"refs/tags/{entry['buildsTag']}^{{}}").decode().strip()
            description += f" (actual {item.mode + ' ' + item.oid if item else 'missing'}, expected 160000 {oid} from {entry['buildsTag']})"
        elif difference.reason == "partial":
            description += " (owned partial entry is missing, malformed, or differs)"
        lines.append(escaped(description))
        if (difference.kind in {"whole", "whole-dir"} and wanted is not None
                and wanted.mode in {"100644", "100755"}
                and (item is None or item.mode in {"100644", "100755"})):
            old = (actual.read(path) or b"").decode("utf-8", "backslashreplace")
            new = expected.read(source).decode("utf-8", "backslashreplace")
            lines.extend(escaped(line) for line in difflib.unified_diff(
                old.split("\n"), new.split("\n"), fromfile="actual/" + path,
                tofile="expected/" + path, lineterm=""))
    return tuple(lines)


def read_bounded(snapshot: perimeter.Snapshot, path: str, limit: int = MAX_DOCUMENT_BYTES) -> bytes:
    """Check object size before materializing an untrusted document/blob."""
    item = snapshot.items.get(path)
    if item is None or item.mode not in {"100644", "100755"}:
        raise ExpectedStateError("missing or non-regular expected source: " + path)
    size = int(snapshot.git.run("cat-file", "-s", item.oid).strip())
    if size > limit:
        raise ExpectedStateError("source exceeds 4 MiB limit: " + path)
    data = snapshot.read(path)
    if data is None or len(data) > limit:
        raise ExpectedStateError("source exceeds 4 MiB limit: " + path)
    return data


@dataclass(frozen=True)
class AcceptedState:
    """Live accepted objects, valid only inside acquire_expected's context."""

    expected: perimeter.Snapshot
    document: dict
    rendered_root: str
    delivered_sha: str
    builds: Git


def _expected_owned_oids(expected: perimeter.Snapshot, document: dict, rendered_root: str,
                         repository: str, module_root: str) -> tuple[str, ...]:
    """Enumerate regular owned blobs that comparison and approvals will read."""
    if module_root:
        return ()
    prefix = rendered_root + "/" if rendered_root else ""
    oids: list[str] = []
    for entry in document["entries"]:
        kind = entry["kind"]
        if kind == "whole":
            item = expected.items.get(prefix + entry["path"])
            if item is not None and item.mode != "160000":
                oids.append(item.oid)
        elif kind == "whole-dir":
            dir_prefix = prefix + entry["path"] + "/"
            for path, item in expected.items.items():
                if path.startswith(dir_prefix) and item.mode != "160000":
                    oids.append(item.oid)
    approvals_path = "policies/maintainer-approvals/" + repository.split("/")[1] + ".json"
    approvals = expected.items.get(approvals_path)
    if approvals is not None and approvals.mode in {"100644", "100755"}:
        oids.append(approvals.oid)
    return tuple(dict.fromkeys(oid for oid in oids if oid not in expected._blobs))


@contextmanager
def acquire_expected(*, repository: str, workspace: perimeter.Snapshot | None = None,
                     module_root: str = "", expected_source: str = "", delivered_sha: str = "",
                     transport: AnonymousTransport | None = None, additional_tags: tuple[str, ...] = ()):
    """Pin the accepted branch once and retain its objects until context exit.

    The optional requested ancestor remains the release reader's contract.
    Restore supplies no ancestor and therefore always acquires current accepted
    state anew. There are no production remote or filesystem overrides.
    """
    validate_context(repository, module_root, expected_source)
    if delivered_sha and not SHA.fullmatch(delivered_sha):
        raise ExpectedStateError("delivered-sha must be a full commit SHA")
    transport = transport or AnonymousTransport()
    yielded = False
    try:
        with tempfile.TemporaryDirectory(prefix="hexalith-expected-") as directory:
            temporary = Path(directory)
            name = module_root.rsplit("/", 1)[-1] if module_root else repository.split("/")[1]
            if module_root:
                if delivered_sha:
                    raise ExpectedStateError("delivered-sha is unavailable for the committed Builds sample fixture")
                if workspace is None:
                    raise ExpectedStateError("committed sample workspace is unavailable")
                git = workspace.git
                expected_tree = git.run("rev-parse", "--verify", workspace.ref + ":" + expected_source).decode().strip()
                expected = git.snapshot(expected_tree)
                pinned = workspace.ref
            else:
                branch = "delivered/" + name
                try:
                    accepted = transport.clone(temporary / "delivered", branch)
                except ExpectedStateError as error:
                    raise ExpectedStateError("accepted branch " + branch + " could not be acquired anonymously",
                                             *error.diagnostics) from error
                tip = accepted.run("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
                if not SHA.fullmatch(tip):
                    raise ExpectedStateError("delivered branch did not resolve to a commit")
                pinned = delivered_sha or tip
                if delivered_sha and delivered_sha != tip:
                    if accepted.run("rev-parse", "--is-shallow-repository").strip() == b"true":
                        try:
                            transport.deepen(accepted, branch)
                        except ExpectedStateError as error:
                            raise ExpectedStateError("cannot establish delivered-sha ancestry in " + branch,
                                                     *error.diagnostics) from error
                    # Check ancestry at the original acquired tip, even if the
                    # branch advanced during deepening. Never fetch a bare SHA.
                    ancestors = accepted.run("rev-list", tip).decode().splitlines()
                    if pinned not in ancestors:
                        raise ExpectedStateError("requested delivered-sha is unavailable or not an ancestor of the accepted branch")
                expected = accepted.snapshot(pinned)
            manifest = "rendered/" + name + ".perimeter.json"
            item = expected.items.get(manifest)
            if item is None or item.mode not in {"100644", "100755"}:
                raise ExpectedStateError("missing or non-regular expected perimeter: " + manifest)
            document = perimeter_config.load_bytes(read_bounded(expected, manifest), source=manifest)
            rendered_root = "rendered/" + name
            tags = tuple(sorted({entry["buildsTag"] for entry in document["entries"]
                                 if entry["kind"] == "gitlink"} | set(additional_tags)))
            owned_oids = _expected_owned_oids(expected, document, rendered_root, repository, module_root)
            prefetch = (len(owned_oids) > 1 and hasattr(expected.git, "prefetch_blobs"))
            try:
                if tags and prefetch:
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        builds_future = pool.submit(transport.builds, temporary / "builds", tags)
                        prefetch_future = pool.submit(expected.git.prefetch_blobs, owned_oids)
                        builds = builds_future.result()
                        prefetch_future.result()
                else:
                    if prefetch:
                        expected.git.prefetch_blobs(owned_oids)
                    builds = transport.builds(temporary / "builds", tags) if tags else expected.git
            except ExpectedStateError as error:
                raise ExpectedStateError("trusted Builds tag objects are unavailable: " + ", ".join(tags),
                                         *error.diagnostics) from error
            yielded = True
            yield AcceptedState(expected, document, rendered_root, pinned, builds)
    except ExpectedStateError:
        raise
    except (perimeter.PerimeterError, perimeter_config.ConfigError, OSError, UnicodeError, ValueError) as error:
        if yielded:
            raise
        raise ExpectedStateError("expected-state comparison unavailable: " + str(error)) from error


def approved_revisions(expected: perimeter.Snapshot, repository: str) -> frozenset[str]:
    """Only the pinned, accepted CiCd tree can attest to a protected change."""
    path = "policies/maintainer-approvals/" + repository.split("/")[1] + ".json"
    if path not in expected.items:
        return frozenset()
    try:
        return maintainer_approvals.load(read_bounded(expected, path), repository)
    except ValueError as error:
        raise ExpectedStateError("invalid maintainer approval record: " + path) from error


def compare_repository(actual: perimeter.Git, *, repository: str, ref: str = "HEAD",
                       module_root: str = "", expected_source: str = "",
                       delivered_sha: str = "", transport: AnonymousTransport | None = None,
                       workspace: perimeter.Snapshot | None = None) -> Comparison | None:
    """Compare an exact tree to a pinned accepted branch or committed sample."""
    validate_context(repository, module_root, expected_source)
    if repository == BUILDS_REPOSITORY and not module_root:
        return None
    git = Git(actual.root)
    try:
        if workspace is None or workspace.git.root != git.root:
            workspace = tree_snapshot(git, ref)
        else:
            expected_tree = git.run("rev-parse", "--verify", "--end-of-options", ref + "^{tree}").decode().strip()
            if workspace.ref != expected_tree:
                workspace = tree_snapshot(git, ref)
        actual_tree = git.run("rev-parse", "--verify", workspace.ref + ":" + module_root).decode().strip() if module_root else workspace.ref
        actual_snapshot = git.snapshot(actual_tree) if module_root else workspace
        with acquire_expected(repository=repository, workspace=workspace, module_root=module_root,
                              expected_source=expected_source, delivered_sha=delivered_sha,
                              transport=transport) as accepted:
            drift = tuple(perimeter.compare(accepted.document, actual_snapshot, expected=accepted.expected,
                rendered_root=accepted.rendered_root, builds=accepted.builds))
            return Comparison(drift, actual_snapshot, workspace, accepted.document,
                accepted.rendered_root, accepted.delivered_sha,
                _report(drift, actual_snapshot, accepted.expected, accepted.document,
                        accepted.rendered_root, accepted.builds),
                frozenset() if module_root else approved_revisions(accepted.expected, repository))
    except ExpectedStateError:
        raise
    except (perimeter.PerimeterError, perimeter_config.ConfigError, OSError, UnicodeError) as error:
        raise ExpectedStateError("expected-state comparison unavailable: " + str(error)) from error
