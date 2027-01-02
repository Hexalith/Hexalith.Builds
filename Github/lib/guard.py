#!/usr/bin/env python3
"""Read-only ownership, action, audit and trusted commit-policy guard."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_config import ConfigError
import expected_state
import audit_lint
import guard_actions
import guard_commitlint
from guard_tools import Tools


def outputs(values):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as stream:
            for key, value in values.items():
                stream.write(f"{key}={value}\n")


PROTECTED_PATHS = (
    "agents.md",
    "claude.md",
    ".github/copilot-instructions.md",
    ".devcontainer.json",
    ".devcontainer",
)


def _is_protected_path(path: str) -> bool:
    folded = path.casefold()
    return any(folded == target or folded.startswith(target + "/") for target in PROTECTED_PATHS)


def _tree_entry(git, commit: str, path: str) -> tuple[str, str, str] | None:
    record = git.run("ls-tree", "--full-tree", "-z", commit, "--", path)
    if not record:
        return None
    header, _, _ = record.partition(b"\0")[0].partition(b"\t")
    mode, kind, oid = header.decode("ascii").split()
    return mode, kind, oid


def _tree_item(git, commit: str, path: str) -> tuple[str, str] | None:
    entry = _tree_entry(git, commit, path)
    return (entry[0], entry[2]) if entry is not None and entry[1] == "blob" else None


def _bounded_blob(git, oid: str) -> bytes | None:
    size = int(git.run("cat-file", "-s", oid).strip())
    if size > expected_state.MAX_DOCUMENT_BYTES:
        return None
    data = git.run("cat-file", "blob", oid)
    return data if len(data) <= expected_state.MAX_DOCUMENT_BYTES else None


def _split_marker_block(text: str) -> tuple[str, str] | None:
    begin = expected_state.perimeter_config.BEGIN
    end = expected_state.perimeter_config.END
    begin_count, end_count = text.count(begin), text.count(end)
    if begin_count == 0 and end_count == 0:
        return None
    if begin_count != 1 or end_count != 1 or text.index(begin) >= text.index(end):
        raise expected_state.perimeter.PerimeterError("malformed marker block")
    start, stop = text.index(begin), text.index(end) + len(end)
    return text[:start], text[stop:]


def _marker_only_change(git, before: str | None, revision: str, path: str) -> bool:
    """Whether a diff on an owned marker-block file leaves all foreign bytes identical."""
    if before is None:
        return False
    old_item = _tree_item(git, before, path)
    new_item = _tree_item(git, revision, path)
    if old_item is None or new_item is None:
        return False
    old_mode, old_oid = old_item
    new_mode, new_oid = new_item
    if old_mode != new_mode or old_mode not in {"100644", "100755"}:
        return False
    old_blob = _bounded_blob(git, old_oid)
    new_blob = _bounded_blob(git, new_oid)
    if old_blob is None or new_blob is None:
        return False
    try:
        old_text = old_blob.decode("utf-8")
        new_text = new_blob.decode("utf-8")
        old_parts = _split_marker_block(old_text)
        new_parts = _split_marker_block(new_text)
    except (UnicodeError, expected_state.perimeter.PerimeterError):
        return False
    if old_parts is None:
        return new_parts is not None and new_parts[0] == old_text and new_parts[1] in {"", "\n", "\r\n"}
    if new_parts is None:
        return old_parts[0] == new_text and old_parts[1] in {"", "\n", "\r\n"}
    return old_parts == new_parts


def _stale_merge_parent(git, revision: str, before: str, keepers: list[str], path: str,
                        *, drifted_markers=frozenset()) -> bool:
    """Whether `before` never changed `path` since diverging from a preserved `keeper`."""
    before_entry = _tree_entry(git, before, path)
    revision_entry = _tree_entry(git, revision, path)
    for keeper in keepers:
        if keeper == before:
            continue
        keeper_entry = _tree_entry(git, keeper, path)
        preserved = (revision_entry == keeper_entry
                     or (path in drifted_markers and _marker_only_change(git, keeper, revision, path)))
        if not preserved:
            continue
        merge_bases = git.run("merge-base", "--all", before, keeper, check=False).decode("ascii").split()
        if merge_bases and all(_tree_entry(git, base, path) == before_entry for base in merge_bases):
            return True
    return False


def check_protected_changes(git, commits, approved_revisions, *, drifted_markers=frozenset(),
                            single_commit_dispatch: bool = False):
    """Check each change, including deletions, renames, case variants and merges."""
    selected = set(commits)
    for revision in commits:
        if revision in approved_revisions:
            continue
        parents = git.run("show", "-s", "--format=%P", revision).decode("ascii").split()
        # Compare a merge against every parent so neither external nor internal
        # parents can hide a protected deletion or edit. Exempt a parent only
        # when it stayed identical to every merge-base with a preserved keeper.
        if len(parents) < 2:
            keepers: list[str] = []
        elif single_commit_dispatch:
            keepers = parents[:1]
        else:
            keepers = [parent for parent in parents if parent not in selected]
        for before in (parents if parents else [None]):
            arguments = [before, revision] if before is not None else [revision]
            changed = git.run("diff-tree", "--root", "--no-commit-id", "--no-renames", "-r",
                              "--name-only", "-z", *arguments, "--")
            for raw_path in changed.split(b"\0"):
                if not raw_path:
                    continue
                try:
                    path = raw_path.decode("utf-8")
                    utf8_ok = True
                except UnicodeError:
                    path = raw_path.decode("utf-8", "backslashreplace")
                    utf8_ok = False
                if not _is_protected_path(path):
                    continue
                if utf8_ok and path in drifted_markers and _marker_only_change(git, before, revision, path):
                    continue
                if utf8_ok and before is not None and keepers and _stale_merge_parent(
                        git, revision, before, keepers, path, drifted_markers=drifted_markers):
                    continue
                raise expected_state.ExpectedStateError(
                    f"{revision}: {path} requires maintainer approval in the accepted CiCd delivery")


def _load_event_payload(event_path: str, event, commit_range) -> dict:
    if commit_range is not None:
        return {}
    return guard_commitlint.load_event(event_path) if event_path else ({} if event is None else event)


def run(workspace: str | Path, *, repository: str, module_root: str = "",
        expected_source: str = "", ref: str = "HEAD", transport=None, emit=outputs,
        event_name: str = "workflow_dispatch", event=None, event_path="", commit_range=None,
        tool_factory=Tools, actual_snapshot=None):
    emit({"drift": "false"})
    expected_state.validate_context(repository, module_root, expected_source)
    if ref == "index":
        raise expected_state.ExpectedStateError("guard comparison requires a committed Git tree, not the index")
    git = expected_state.Git(workspace)
    # Freeze content and dispatch identity together before any successor tools.
    frozen_head = git.run("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    comparison = expected_state.compare_repository(git, repository=repository, ref=frozen_head,
        module_root=module_root, expected_source=expected_source, transport=transport,
        workspace=actual_snapshot)
    if comparison is not None:
        if comparison.drift:
            # Never authorize automated restore when the evaluated commit range
            # has an unapproved protected change, a commit-policy violation, or
            # an invalid event range.
            try:
                payload = _load_event_payload(event_path, event, commit_range)
                commits, title = guard_commitlint.select(git, event_name=event_name, event=payload,
                                                         frozen_head=frozen_head, commit_range=commit_range)
                if not module_root:
                    drifted_markers = frozenset(
                        item.path for item in comparison.drift if item.kind == "marker-block"
                    )
                    check_protected_changes(git, commits, comparison.approved_revisions,
                                            drifted_markers=drifted_markers,
                                            single_commit_dispatch=(commit_range is None and event_name == "workflow_dispatch"))
                if commits or title is not None:
                    with tempfile.TemporaryDirectory(prefix="hexalith-guard-tools-") as directory:
                        tools = tool_factory(Path(directory))
                        guard_commitlint.lint(git, tools, event_name=event_name, event=payload,
                                              frozen_head=frozen_head, commit_range=commit_range,
                                              selection=(commits, title))
            except expected_state.ExpectedStateError as error:
                raise expected_state.ExpectedStateError(*comparison.report, *error.diagnostics) from error
            emit({"drift": "true"})
            comparison.require_clean()
        actual, workspace_snapshot = comparison.actual, comparison.workspace
    else:
        actual = workspace_snapshot = expected_state.tree_snapshot(git, frozen_head)
    try:
        config = expected_state.load_ci(actual, repository=repository, module_root=module_root)
    except ConfigError as error:
        raise expected_state.ExpectedStateError(error) from error
    missing = []
    for action in sorted(set(config["hooks"]) | set(config["jobs"])):
        path = ".github/actions/" + action + "/action.yml"
        metadata = workspace_snapshot.items.get(path)
        if metadata is None or metadata.mode not in {"100644", "100755"}:
            missing.append(f"enabled action {action!r} has no regular committed workspace-root {path}")
    if missing:
        raise expected_state.ExpectedStateError(*missing)
    if comparison is not None:
        payload = _load_event_payload(event_path, event, commit_range)
        # Validate event endpoints before a network install. A malformed event
        # never silently becomes dispatch/HEAD or a one-commit range.
        commits, title = guard_commitlint.select(git, event_name=event_name, event=payload,
                                                 frozen_head=frozen_head, commit_range=commit_range)
        if not module_root:
            check_protected_changes(git, commits, comparison.approved_revisions,
                                    single_commit_dispatch=(commit_range is None and event_name == "workflow_dispatch"))
        audit_lint.lint(actual)
        actions_present = guard_actions.has_actions(workspace_snapshot)
        if actions_present or commits or title is not None:
            with tempfile.TemporaryDirectory(prefix="hexalith-guard-tools-") as directory:
                tools = tool_factory(Path(directory))
                if actions_present:
                    guard_actions.lint(workspace_snapshot, tools)
                if commits or title is not None:
                    guard_commitlint.lint(git, tools, event_name=event_name, event=payload,
                                          frozen_head=frozen_head, commit_range=commit_range,
                                          selection=(commits, title))
    print("CI/CD owned content and enabled actions match; guard policy passed.")
    return comparison


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref", default="HEAD", help="pinned Git commit/tree to inspect")
    parser.add_argument("--commit-base", help="trusted explicit local full commit endpoint")
    parser.add_argument("--commit-head", help="trusted explicit local full commit endpoint")
    args = parser.parse_args()
    try:
        if sys.version_info < (3, 12):
            raise expected_state.ExpectedStateError("Python 3.12 or later is required")
        if bool(args.commit_base) != bool(args.commit_head):
            raise expected_state.ExpectedStateError("explicit commit range requires both endpoints")
        event_name = os.environ.get("CI_EVENT_NAME", os.environ.get("GITHUB_EVENT_NAME", ""))
        event_path = os.environ.get("CI_EVENT_PATH") or os.environ.get("GITHUB_EVENT_PATH", "")
        # Read payload lazily: ownership failures retain precedence and Builds
        # root does not require event data or perform module lint work.
        run(os.environ.get("GITHUB_WORKSPACE", os.getcwd()),
            repository=os.environ.get("CI_REPOSITORY", ""),
            module_root=os.environ.get("CI_MODULE_ROOT", ""),
            expected_source=os.environ.get("CI_EXPECTED_SOURCE", ""), ref=args.ref,
            event_name=event_name, event_path=event_path,
            commit_range=(args.commit_base, args.commit_head) if args.commit_base else None)
        return 0
    except (expected_state.ExpectedStateError, expected_state.perimeter.PerimeterError, OSError, UnicodeError) as error:
        if not isinstance(error, expected_state.ExpectedStateError):
            error = expected_state.ExpectedStateError(error)
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
