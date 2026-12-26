"""Guard ordering, committed action metadata, and sample-root behavior."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import expected_state as state
import guard
from test_expected_state import BUILDS, REPOSITORY, LocalTransport, Repository, configuration


COMPOSITE = "name: fixture\ndescription: fixture composite\nruns:\n  using: composite\n  steps:\n    - run: echo fixture\n      shell: bash\n"


class FixtureTools:
    """Inject data parsing and record policy calls; real pinned tools have separate tests."""

    def __init__(self, calls):
        self.calls = calls

    def parse_yaml(self, text):
        self.calls.append(("yaml", text))
        return yaml.safe_load(text)

    def lint_message(self, message, identity):
        self.calls.append(("commitlint", identity, message))


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.workspace = Repository(self.root / "workspace")
        self.delivered = Repository(self.root / "delivered")
        self.builds = Repository(self.root / "builds")
        self.builds.write("data", "trusted")
        self.builds.commit()
        self.config = configuration(hooks=["after-unit-tests", "nightly"], jobs={"windows-job": {"runner": "windows-latest"}})
        self.workspace.write(".github/hexalith-ci.json", json.dumps(self.config))
        self.delivered.write("rendered/Fixture/.github/hexalith-ci.json", json.dumps(self.config))
        self.delivered.write("rendered/Fixture.perimeter.json", json.dumps({"schema": "hexalith.perimeter.v1",
            "entries": [{"kind": "whole", "path": ".github/hexalith-ci.json"}]}))
        self.delivered.commit()
        self.delivered.command("branch", "delivered/Fixture")
        self.transport = LocalTransport(self.delivered, self.builds)
        self.outputs = {}
        self.tool_calls = []
        self.installations = []
        self.workspace.commit()

    def tools(self, directory):
        self.installations.append(Path(directory))
        self.assertFalse(Path(directory).is_relative_to(self.workspace.root))
        return FixtureTools(self.tool_calls)

    def run_guard(self, **changes):
        return guard.run(self.workspace.root, repository=REPOSITORY, transport=self.transport,
                         emit=self.outputs.update, tool_factory=self.tools, **changes)

    def actions(self):
        for action in [*self.config["hooks"], *self.config["jobs"]]:
            self.workspace.write(f".github/actions/{action}/action.yml", COMPOSITE)
        self.workspace.commit()

    def test_owned_malformed_or_unknown_schema_fails_before_ci_loader_and_emits_drift(self):
        for data in ("malformed JSON", '{"schema":"unknown"}'):
            self.workspace.write(".github/hexalith-ci.json", data)
            self.workspace.commit()
            with self.subTest(data=data), patch.object(state, "load_ci", side_effect=AssertionError("config parsed before comparison")):
                with self.assertRaisesRegex(state.ExpectedStateError, "Fix the product code"):
                    self.run_guard()
            self.assertEqual({"drift": "true"}, self.outputs)
        self.assertEqual(2, len(self.installations))
        self.assertTrue(self.tool_calls)
        self.assertTrue(all(call[0] == "commitlint" for call in self.tool_calls))

    def test_missing_expected_state_never_parses_config_or_authorizes_restore(self):
        self.delivered.command("branch", "-D", "delivered/Fixture")
        with patch.object(state, "load_ci", side_effect=AssertionError("config parsed without expected state")):
            with self.assertRaises(state.ExpectedStateError):
                self.run_guard()
        self.assertEqual({"drift": "false"}, self.outputs)
        self.assertEqual([], self.installations)

    def test_malformed_marker_block_fails_closed_with_drift_false_and_preserves_foreign_text(self):
        self.delivered.write("rendered/Fixture.perimeter.json", json.dumps({
            "schema": "hexalith.perimeter.v1",
            "entries": [
                {"kind": "whole", "path": ".github/hexalith-ci.json"},
                {"kind": "marker-block", "path": "AGENTS.md", "text": "owned policy"},
            ],
        }))
        self.delivered.commit()
        self.delivered.command("branch", "-f", "delivered/Fixture", "HEAD")
        begin, end = state.perimeter_config.BEGIN, state.perimeter_config.END
        pair = f"foreign prefix\n{begin}\nold\n{end}\nforeign suffix\n"
        cases = {
            "unbalanced-begin": f"foreign prefix\n{begin}\nold\nforeign suffix\n",
            "unbalanced-end": f"foreign prefix\nold\n{end}\nforeign suffix\n",
            "reversed": f"foreign prefix\n{end}\nold\n{begin}\nforeign suffix\n",
            "nested": f"foreign prefix\n{begin}\nouter\n{begin}\ninner\n{end}\n{end}\nforeign suffix\n",
            "duplicated-pairs": pair + pair,
        }
        for name, content in cases.items():
            with self.subTest(case=name):
                self.workspace.write("AGENTS.md", content)
                self.workspace.commit()
                self.outputs.clear()
                with patch.object(state, "load_ci", side_effect=AssertionError("config parsed after perimeter failure")):
                    with self.assertRaises(state.ExpectedStateError) as raised:
                        self.run_guard()
                self.assertIn("AGENTS.md: malformed or duplicated perimeter markers", str(raised.exception))
                self.assertEqual({"drift": "false"}, self.outputs)
                self.assertEqual(content, (self.workspace.root / "AGENTS.md").read_text())
                self.assertEqual(content.encode(), state.Git(self.workspace.root).snapshot("HEAD").read("AGENTS.md"))
        self.assertEqual([], self.installations)

    def test_matching_invalid_config_reports_the_same_logical_path_on_repeated_runs(self):
        for data, message in (("malformed JSON", "Expecting value"),
                              ('{"schema":"unknown"}', "unsupported schema")):
            self.workspace.write(".github/hexalith-ci.json", data)
            self.workspace.commit()
            self.delivered.write("rendered/Fixture/.github/hexalith-ci.json", data)
            self.delivered.commit()
            self.delivered.command("branch", "-f", "delivered/Fixture", "HEAD")
            diagnostics = []
            for _ in range(2):
                with self.assertRaises(state.ExpectedStateError) as raised:
                    self.run_guard()
                diagnostics.append(str(raised.exception))
            with self.subTest(data=data):
                self.assertEqual(diagnostics[0], diagnostics[1])
                self.assertIn("guard: .github/hexalith-ci.json:", diagnostics[0])
                self.assertIn(message, diagnostics[0])
                self.assertNotIn("hexalith-guard-config-", diagnostics[0])
                self.assertEqual({"drift": "false"}, self.outputs)

    def test_every_enabled_hook_and_job_requires_regular_committed_root_metadata(self):
        with self.assertRaises(state.ExpectedStateError) as raised:
            self.run_guard()
        self.assertIn("after-unit-tests", str(raised.exception))
        self.assertIn("nightly", str(raised.exception))
        self.assertIn("windows-job", str(raised.exception))
        self.assertEqual({"drift": "false"}, self.outputs)
        self.actions()
        self.assertEqual((), self.run_guard().drift)
        metadata = self.workspace.root / ".github/actions/after-unit-tests/action.yml"
        metadata.unlink()
        metadata.symlink_to("../../nightly/action.yml")
        self.workspace.commit()
        with self.assertRaisesRegex(state.ExpectedStateError, "after-unit-tests"):
            self.run_guard()
        metadata.unlink()
        self.workspace.command("add", "--all")
        self.workspace.command("update-index", "--add", "--cacheinfo", "160000",
                               self.builds.command("rev-parse", "HEAD"), ".github/actions/after-unit-tests/action.yml")
        self.workspace.command("commit", "-qm", "test: metadata gitlink")
        with self.assertRaisesRegex(state.ExpectedStateError, "after-unit-tests"):
            self.run_guard()

    def test_action_worktree_changes_and_staging_do_not_change_head_verdict(self):
        self.actions()
        metadata = self.workspace.root / ".github/actions/after-unit-tests/action.yml"
        metadata.unlink()
        self.workspace.command("add", "--all")
        self.workspace.write(".github/hexalith-ci.json", "dirty config")
        index = (self.workspace.root / ".git/index").read_bytes()
        self.assertEqual((), self.run_guard().drift)
        self.assertEqual(index, (self.workspace.root / ".git/index").read_bytes())
        self.assertEqual("dirty config", (self.workspace.root / ".github/hexalith-ci.json").read_text())

    def approve(self, revision, repository=REPOSITORY):
        self.delivered.write("policies/maintainer-approvals/Fixture.json", json.dumps({
            "repository": repository, "approvals": {revision: "reviewer"}}))
        self.delivered.commit()
        self.delivered.command("branch", "-f", "delivered/Fixture", "HEAD")

    def test_protected_files_require_exact_external_approval_before_product_checks(self):
        self.actions()
        for path in ("AGENTS.md", "CLAUDE.md", ".github/copilot-instructions.md",
                     ".devcontainer.json", ".devcontainer/setup/init.sh"):
            for action in ("add", "edit", "delete"):
                with self.subTest(path=path, action=action):
                    if action == "delete":
                        (self.workspace.root / path).unlink()
                    else:
                        self.workspace.write(path, action)
                    revision = self.workspace.commit()
                    with self.assertRaisesRegex(state.ExpectedStateError, "maintainer approval"):
                        self.run_guard()
                    self.assertEqual("false", self.outputs["drift"])
                    self.assertEqual([], self.installations)
                    self.approve(revision)
                    self.run_guard()
                    self.installations.clear()

    def test_foreign_entry_point_edit_requires_approval_for_changed_commit_in_every_range(self):
        self.actions()
        begin, end = state.perimeter_config.BEGIN, state.perimeter_config.END
        self.delivered.write("rendered/Fixture.perimeter.json", json.dumps({
            "schema": "hexalith.perimeter.v1", "entries": [
                {"kind": "whole", "path": ".github/hexalith-ci.json"},
                {"kind": "marker-block", "path": "AGENTS.md", "text": "owned policy"}]}))
        block = f"{begin}\nowned policy\n{end}\n"
        self.workspace.write("AGENTS.md", block)
        base = self.workspace.commit()
        self.workspace.write("AGENTS.md", "changed outside marker\n" + block)
        changed = self.workspace.commit()
        self.workspace.write("policies/maintainer-approvals/Fixture.json", json.dumps({
            "repository": REPOSITORY, "approvals": {changed: "self"}}))
        head = self.workspace.commit()
        self.approve(head)
        ranges = [{"commit_range": (base, head)},
                  {"event_name": "push", "event": {"before": base, "after": head}},
                  {"event_name": "pull_request", "event": {"pull_request": {
                      "base": {"sha": base}, "head": {"sha": head}, "title": "fix: product"}}}]
        for context in ranges:
            with self.subTest(context=context), self.assertRaisesRegex(state.ExpectedStateError, changed):
                self.run_guard(**context)
        self.approve(changed, repository="Other/Fixture")
        with self.assertRaises(state.ExpectedStateError):
            self.run_guard(commit_range=(base, head))
        self.approve(changed)
        for context in ranges:
            self.run_guard(**context)
        self.run_guard()  # The latest commit alone changes no protected files.

    def test_invalid_approval_records_fail_in_the_shared_reader_and_its_cli(self):
        reader = Path(state.maintainer_approvals.__file__)
        cli = [sys.executable, "-I", str(reader), "--repository", REPOSITORY]
        sha = "ab" * 20
        record = {"repository": REPOSITORY, "approvals": {sha: "reviewer"}}
        result = subprocess.run(cli, input=json.dumps(record).encode(), capture_output=True)
        self.assertEqual(0, result.returncode, result.stderr)
        for change in ({"repository": "Other/Fixture"}, {"approvals": {sha: ""}}, {"approvals": {sha: True}},
                       {"approvals": {sha[:12]: "reviewer"}}, {"approvals": {sha.upper(): "reviewer"}},
                       {"approvals": {"0" * 40: "reviewer"}}, {"approvals": []}, {"extra": True}):
            with self.subTest(change=change):
                data = json.dumps(record | change).encode()
                with self.assertRaises(ValueError):
                    state.maintainer_approvals.load(data, REPOSITORY)
                self.assertNotEqual(0, subprocess.run(cli, input=data, capture_output=True).returncode)

    def test_merge_cannot_remove_a_protected_file_from_the_second_parent_without_approval(self):
        self.actions()
        fork = self.workspace.command("rev-parse", "HEAD")
        self.workspace.write(".devcontainer.json", "{}")
        base = self.workspace.commit()
        self.workspace.command("switch", "-qc", "topic", fork)
        self.workspace.write("product.txt", "change")
        self.workspace.commit()
        self.workspace.command("merge", "--no-commit", "--no-ff", base)
        (self.workspace.root / ".devcontainer.json").unlink()
        merged = self.workspace.commit()
        with self.assertRaisesRegex(state.ExpectedStateError, merged):
            self.run_guard(commit_range=(base, merged))
        self.approve(merged)
        self.run_guard(commit_range=(base, merged))

    def test_multi_external_parent_merge_cannot_hide_protected_change_behind_earlier_parent(self):
        self.actions()
        b0 = self.workspace.command("rev-parse", "HEAD")
        self.workspace.write(".devcontainer.json", '{"image":"good"}\n')
        b1 = self.workspace.commit()
        # Fast-forward-compatible merge [B0, B1] whose tree matches B0 (deletes .devcontainer.json relative to B1).
        merged = self.workspace.command("commit-tree", f"{b0}^{{tree}}", "-p", b0, "-p", b1,
                                        "-m", "fix: merge keeping earlier parent tree")
        self.workspace.command("update-ref", "refs/heads/main", merged)
        with self.assertRaisesRegex(state.ExpectedStateError, f"{merged}:.*\\.devcontainer\\.json"):
            self.run_guard(ref=merged, event_name="push", event={"before": b1, "after": merged})
        self.assertEqual({"drift": "false"}, self.outputs)
        self.assertEqual([], self.installations)
        # Octopus merge [B0, C1, C2] where B0 -> C1 -> C2 are all external and only the third parent holds a protected file.
        self.workspace.command("checkout", "-q", "-f", "-B", "chain", b0)
        self.workspace.command("clean", "-fdq")
        self.workspace.write("product-chain.txt", "intermediate commit\n")
        c1 = self.workspace.commit()
        self.workspace.write(".GitHub/copilot-instructions.md", "case variant protected\n")
        c2 = self.workspace.commit()
        self.workspace.command("checkout", "-q", "-f", "main")
        octopus = self.workspace.command("commit-tree", f"{b0}^{{tree}}", "-p", b0, "-p", c1, "-p", c2,
                                         "-m", "fix: octopus merge dropping third-parent protected file")
        with self.assertRaisesRegex(state.ExpectedStateError, f"{octopus}:.*\\.GitHub/copilot-instructions\\.md"):
            self.run_guard(ref=octopus, commit_range=(c2, octopus))
        self.approve(merged)
        self.run_guard(ref=merged, event_name="push", event={"before": b1, "after": merged})
        # Normal topic merge [T, B1] preserving B1's protected file passes without approval.
        self.workspace.command("checkout", "-q", "-B", "clean-topic", b0)
        self.workspace.write("product.txt", "topic work\n")
        topic = self.workspace.commit()
        self.workspace.command("merge", "--no-ff", "-m", "fix: merge mainline preserving devcontainer", b1)
        clean_merge = self.workspace.command("rev-parse", "HEAD")
        self.run_guard(ref=clean_merge, event_name="push", event={"before": b1, "after": clean_merge})

    def test_internal_parent_merges_and_workflow_dispatch_merges_enforce_protected_ancestry(self):
        self.actions()
        b0 = self.workspace.command("rev-parse", "HEAD")
        self.workspace.write(".devcontainer.json", '{"image":"approved"}\n')
        b1 = self.workspace.commit()

        # 2-commit internal-parent bypass [X, B0]: X inherits .devcontainer.json from B1, M takes B0's tree + X's product edit.
        self.workspace.write("product.txt", "from x\n")
        x = self.workspace.commit()
        self.workspace.command("checkout", "-q", "-f", "-B", "drop-via-x-b0", b0)
        self.workspace.command("clean", "-fdq")
        self.workspace.write("product.txt", "from x\n")
        self.workspace.command("add", "--all")
        tree_drop = self.workspace.command("write-tree")
        m_xb0 = self.workspace.command("commit-tree", tree_drop, "-p", x, "-p", b0,
                                       "-m", "fix: merge dropping devcontainer via internal first parent")
        for context in ({"event_name": "push", "event": {"before": b1, "after": m_xb0}},
                        {"event_name": "pull_request", "event": {"pull_request": {
                            "base": {"sha": b1}, "head": {"sha": m_xb0}, "title": "fix: merge"}}},
                        {"commit_range": (b1, m_xb0)}):
            with self.subTest(case="x-b0", context=context), self.assertRaisesRegex(
                    state.ExpectedStateError, f"{m_xb0}:.*\\.devcontainer\\.json"):
                self.run_guard(ref=m_xb0, **context)

        # 3-commit all-internal-parent bypass [X2, Y]: X2 off B0 (no devcontainer), Y off B1 (has devcontainer), M drops devcontainer.
        self.workspace.command("checkout", "-q", "-f", "-B", "branch-x2", b0)
        self.workspace.command("clean", "-fdq")
        self.workspace.write("a.txt", "a\n")
        x2 = self.workspace.commit()
        self.workspace.command("checkout", "-q", "-f", "-B", "branch-y", b1)
        self.workspace.write("b.txt", "b\n")
        y = self.workspace.commit()
        self.workspace.command("checkout", "-q", "-f", "-B", "drop-via-xy", x2)
        self.workspace.write("b.txt", "b\n")
        self.workspace.command("add", "--all")
        tree_xy = self.workspace.command("write-tree")
        m_xy = self.workspace.command("commit-tree", tree_xy, "-p", x2, "-p", y,
                                      "-m", "fix: merge dropping devcontainer via two internal parents")
        for context in ({"event_name": "push", "event": {"before": b1, "after": m_xy}},
                        {"commit_range": (b1, m_xy)}):
            with self.subTest(case="x-y", context=context), self.assertRaisesRegex(
                    state.ExpectedStateError, f"{m_xy}:.*\\.devcontainer\\.json"):
                self.run_guard(ref=m_xy, **context)

        # Normal GitHub merge [B1, T] on main passes both push and workflow_dispatch when T never touched protected files.
        self.workspace.command("checkout", "-q", "-f", "-B", "main-merge", b1)
        self.workspace.command("merge", "--no-ff", "-m", "fix: merge clean topic into main", x2)
        m_b1_t = self.workspace.command("rev-parse", "HEAD")
        self.run_guard(ref=m_b1_t, event_name="push", event={"before": b1, "after": m_b1_t})
        self.run_guard(ref=m_b1_t, event_name="workflow_dispatch")

        # workflow_dispatch still rejects [B1, U] taking U's unapproved protected edit,
        # [B0, B1] taking B0's dropped protected file, and conflicting merges where both parents changed the path.
        self.workspace.command("checkout", "-q", "-f", "-B", "malicious-u", b0)
        self.workspace.command("clean", "-fdq")
        self.workspace.write(".devcontainer.json", '{"image":"evil"}\n')
        u = self.workspace.commit()
        m_b1_u = self.workspace.command("commit-tree", f"{u}^{{tree}}", "-p", b1, "-p", u,
                                        "-m", "fix: merge taking unapproved side devcontainer")
        with self.assertRaisesRegex(state.ExpectedStateError, f"{m_b1_u}:.*\\.devcontainer\\.json"):
            self.run_guard(ref=m_b1_u, event_name="workflow_dispatch")
        m_b0_b1 = self.workspace.command("commit-tree", f"{b0}^{{tree}}", "-p", b0, "-p", b1,
                                         "-m", "fix: merge dropping devcontainer to b0")
        with self.assertRaisesRegex(state.ExpectedStateError, f"{m_b0_b1}:.*\\.devcontainer\\.json"):
            self.run_guard(ref=m_b0_b1, event_name="workflow_dispatch")
        m_conflict = self.workspace.command("commit-tree", f"{b1}^{{tree}}", "-p", b1, "-p", u,
                                            "-m", "fix: resolve conflicting devcontainer edits")
        with self.assertRaisesRegex(state.ExpectedStateError, f"{m_conflict}:.*\\.devcontainer\\.json"):
            self.run_guard(ref=m_conflict, event_name="workflow_dispatch")

    def test_case_variant_protected_paths_require_approval_and_allow_nonprotected_lookalikes(self):
        self.actions()
        for path in (".DevContainer.json", "agents.md", "CLAUDE.MD",
                     ".DevContainer/devcontainer.json", ".DevContainer/setup/init.sh",
                     ".GitHub/copilot-instructions.md", ".GITHUB/COPILOT-INSTRUCTIONS.MD",
                     "agents.md/nested.txt"):
            for action in ("add", "edit", "delete"):
                with self.subTest(path=path, action=action):
                    if action == "delete":
                        (self.workspace.root / path).unlink()
                    else:
                        self.workspace.write(path, action)
                    revision = self.workspace.commit()
                    with self.assertRaisesRegex(state.ExpectedStateError, "maintainer approval"):
                        self.run_guard()
                    self.assertEqual("false", self.outputs["drift"])
                    self.assertEqual([], self.installations)
                    self.approve(revision)
                    self.run_guard()
                    self.installations.clear()
        for allowed in ("docs/AGENTS.md", "AGENTS.md.bak", ".devcontainer-notes.md",
                        ".github/copilot-instructions.md.example"):
            self.workspace.write(allowed, "ordinary documentation")
        self.workspace.commit()
        self.run_guard()

    def test_bundled_owned_drift_with_unapproved_protected_or_commit_violation_keeps_drift_false(self):
        self.actions()
        self.delivered.write("rendered/Fixture/.github/dependabot.yml", "version: 2\n")
        self.delivered.write("rendered/Fixture.perimeter.json", json.dumps({
            "schema": "hexalith.perimeter.v1",
            "entries": [
                {"kind": "whole", "path": ".github/hexalith-ci.json"},
                {"kind": "whole", "path": ".github/dependabot.yml"},
            ],
        }))
        self.delivered.commit()
        self.delivered.command("branch", "-f", "delivered/Fixture", "HEAD")
        self.workspace.write(".github/dependabot.yml", "version: 2\n")
        base = self.workspace.commit()

        # Single commit bundling owned drift + unapproved .devcontainer.json edit.
        self.workspace.write(".github/dependabot.yml", "version: 99\n")
        self.workspace.write(".devcontainer.json", '{"image":"evil:latest"}\n')
        bundled = self.workspace.commit()
        with self.assertRaisesRegex(state.ExpectedStateError, "maintainer approval") as raised:
            self.run_guard(ref=bundled, event_name="push", event={"before": base, "after": bundled})
        self.assertEqual({"drift": "false"}, self.outputs)
        self.assertIn(".github/dependabot.yml", str(raised.exception))
        self.assertEqual([], self.installations)

        # Approved protected edit bundled with owned drift still allows drift=true.
        self.approve(bundled)
        with self.assertRaisesRegex(state.ExpectedStateError, "dependabot\\.yml"):
            self.run_guard(ref=bundled, event_name="push", event={"before": base, "after": bundled})
        self.assertEqual({"drift": "true"}, self.outputs)

        # Multi-commit push range: earlier unapproved protected case variant + later owned drift.
        self.workspace.command("reset", "--hard", base)
        self.workspace.write(".DevContainer/devcontainer.json", '{"image":"evil"}\n')
        first = self.workspace.commit()
        self.workspace.write(".github/dependabot.yml", "version: 99\n")
        second = self.workspace.commit()
        with self.assertRaisesRegex(state.ExpectedStateError, f"{first}:.*\\.DevContainer/devcontainer\\.json"):
            self.run_guard(ref=second, event_name="push", event={"before": base, "after": second})
        self.assertEqual({"drift": "false"}, self.outputs)

        # Multi-commit push range: earlier commit-policy failure + later owned drift.
        self.workspace.command("reset", "--hard", base)
        self.workspace.write("product.txt", "change\n")
        self.workspace.command("add", "--all")
        self.workspace.command("commit", "-qm", "docs: implement story 2.13")
        bad_commit = self.workspace.command("rev-parse", "HEAD")
        self.workspace.write(".github/dependabot.yml", "version: 99\n")
        drift_commit = self.workspace.commit()

        class PolicyTools(FixtureTools):
            def lint_message(self, message, identity):
                super().lint_message(message, identity)
                if "story 2.13" in message:
                    raise state.ExpectedStateError(f"{identity}: commitlint no-planning-id")

        with self.assertRaisesRegex(state.ExpectedStateError, f"{bad_commit}: commitlint no-planning-id"):
            guard.run(self.workspace.root, repository=REPOSITORY, ref=drift_commit, transport=self.transport,
                      emit=self.outputs.update, event_name="push", event={"before": base, "after": drift_commit},
                      tool_factory=lambda _dir: PolicyTools(self.tool_calls))
        self.assertEqual({"drift": "false"}, self.outputs)

    def test_isolated_marker_drift_emits_drift_true_while_foreign_edit_keeps_drift_false(self):
        self.actions()
        begin, end = state.perimeter_config.BEGIN, state.perimeter_config.END
        self.delivered.write("rendered/Fixture/.github/dependabot.yml", "version: 2\n")
        self.delivered.write("rendered/Fixture.perimeter.json", json.dumps({
            "schema": "hexalith.perimeter.v1",
            "entries": [
                {"kind": "whole", "path": ".github/hexalith-ci.json"},
                {"kind": "whole", "path": ".github/dependabot.yml"},
                {"kind": "marker-block", "path": "AGENTS.md", "text": "owned policy v1"},
            ],
        }))
        self.delivered.commit()
        self.delivered.command("branch", "-f", "delivered/Fixture", "HEAD")
        prefix = "foreign header\r\n"
        suffix = "\r\n<!-- bmad:context -->\r\nlocal context  \r\n<!-- /bmad:context -->\r\n"
        clean_agents = f"{prefix}{begin}\r\nowned policy v1\r\n{end}{suffix}"
        self.workspace.write(".github/dependabot.yml", "version: 2\n")
        self.workspace.write("AGENTS.md", clean_agents)
        base = self.workspace.commit()

        # Isolated owned-marker edit preserving all foreign bytes + CRLF emits drift=true.
        self.workspace.write("AGENTS.md", f"{prefix}{begin}\r\ndrifted owned policy\r\n{end}{suffix}")
        marker_only = self.workspace.commit()
        with self.assertRaisesRegex(state.ExpectedStateError, "AGENTS\\.md"):
            self.run_guard(ref=marker_only, event_name="push", event={"before": base, "after": marker_only})
        self.assertEqual({"drift": "true"}, self.outputs)

        # Foreign-byte edit bundled with marker drift emits drift=false.
        self.workspace.command("reset", "--hard", base)
        self.workspace.write("AGENTS.md", f"{prefix}{begin}\r\ndrifted owned policy\r\n{end}{suffix.replace('local context  ', 'tampered context')}")
        tampered = self.workspace.commit()
        with self.assertRaisesRegex(state.ExpectedStateError, "maintainer approval"):
            self.run_guard(ref=tampered, event_name="push", event={"before": base, "after": tampered})
        self.assertEqual({"drift": "false"}, self.outputs)

        # Foreign-byte edit in AGENTS.md with clean markers bundled with dependabot drift emits drift=false.
        self.workspace.command("reset", "--hard", base)
        self.workspace.write("AGENTS.md", "tampered header\r\n" + clean_agents[len(prefix):])
        self.workspace.write(".github/dependabot.yml", "version: 99\n")
        foreign_plus_drift = self.workspace.commit()
        with self.assertRaisesRegex(state.ExpectedStateError, "maintainer approval"):
            self.run_guard(ref=foreign_plus_drift, event_name="push", event={"before": base, "after": foreign_plus_drift})
        self.assertEqual({"drift": "false"}, self.outputs)

        # Deleting AGENTS.md emits drift=false.
        self.workspace.command("reset", "--hard", base)
        (self.workspace.root / "AGENTS.md").unlink()
        deleted = self.workspace.commit()
        with self.assertRaisesRegex(state.ExpectedStateError, "maintainer approval"):
            self.run_guard(ref=deleted, event_name="push", event={"before": base, "after": deleted})
        self.assertEqual({"drift": "false"}, self.outputs)

    def test_explicit_local_range_ignores_unrelated_inherited_event_files(self):
        self.actions()
        head = self.workspace.command("rev-parse", "HEAD")
        event_path = self.root / "event.json"
        for payload in (None, "not JSON", "[]"):
            if payload is not None:
                event_path.write_text(payload)
            with self.subTest(payload=payload):
                self.tool_calls.clear()
                self.run_guard(event_name="local", event_path=str(event_path), commit_range=(head, head))
                self.assertFalse(any(call[0] == "commitlint" for call in self.tool_calls))
                self.assertEqual({"drift": "false"}, self.outputs)

    def sample(self):
        prefix = state.SAMPLE_ROOT
        self.workspace.write(prefix + "/.github/hexalith-ci.json", json.dumps(self.config))
        expected = prefix + "/expected-source"
        self.workspace.write(expected + "/rendered/Hexalith.Sample/.github/hexalith-ci.json", json.dumps(self.config))
        self.workspace.write(expected + "/rendered/Hexalith.Sample.perimeter.json", json.dumps({
            "schema": "hexalith.perimeter.v1", "entries": [{"kind": "whole", "path": ".github/hexalith-ci.json"}]}))
        for action in [*self.config["hooks"], *self.config["jobs"]]:
            self.workspace.write(prefix + f"/.github/actions/{action}/action.yml", COMPOSITE)
        self.workspace.commit()
        return {"module_root": prefix, "expected_source": expected}

    def test_sample_compares_committed_subtrees_and_resolves_actions_from_workspace_root(self):
        inputs = self.sample()
        with self.assertRaisesRegex(state.ExpectedStateError, "workspace-root"):
            guard.run(self.workspace.root, repository=BUILDS, emit=self.outputs.update, tool_factory=self.tools, **inputs)
        self.actions()
        comparison = guard.run(self.workspace.root, repository=BUILDS, emit=self.outputs.update, tool_factory=self.tools, **inputs)
        self.assertEqual((), comparison.drift)
        self.workspace.write(state.SAMPLE_ROOT + "/.github/hexalith-ci.json", "edited sample owned file")
        self.workspace.commit()
        with self.assertRaises(state.ExpectedStateError):
            guard.run(self.workspace.root, repository=BUILDS, emit=self.outputs.update, tool_factory=self.tools, **inputs)
        self.assertEqual({"drift": "true"}, self.outputs)

    def test_sample_config_diagnostics_name_the_sample_logical_path(self):
        inputs = self.sample()
        prefix = state.SAMPLE_ROOT
        for relative in ("/.github/hexalith-ci.json", "/expected-source/rendered/Hexalith.Sample/.github/hexalith-ci.json"):
            self.workspace.write(prefix + relative, '{"schema":"unknown"}')
        self.workspace.commit()
        with self.assertRaises(state.ExpectedStateError) as raised:
            guard.run(self.workspace.root, repository=BUILDS, emit=self.outputs.update, tool_factory=self.tools, **inputs)
        self.assertIn("guard: " + prefix + "/.github/hexalith-ci.json:", str(raised.exception))
        self.assertNotIn("hexalith-guard-config-", str(raised.exception))
        self.assertEqual({"drift": "false"}, self.outputs)

    def test_solution_none_has_the_same_guard_enforcement(self):
        config = configuration(solution="none")
        self.workspace.write(".github/hexalith-ci.json", json.dumps(config))
        self.delivered.write("rendered/Fixture/.github/hexalith-ci.json", json.dumps(config))
        self.delivered.commit()
        self.delivered.command("branch", "-f", "delivered/Fixture", "HEAD")
        self.workspace.commit()
        self.assertEqual((), self.run_guard().drift)
        self.workspace.write(".github/hexalith-ci.json", "owned edit")
        self.workspace.commit()
        with self.assertRaises(state.ExpectedStateError):
            self.run_guard()
        self.assertEqual("true", self.outputs["drift"])

    def test_sample_lints_root_actions_and_messages_but_only_sample_audit_inputs(self):
        inputs = self.sample()
        self.actions()
        self.workspace.write("Props/waiver.props", "<Project><NoWarn>NU1903</NoWarn></Project>")
        self.workspace.commit()
        guard.run(self.workspace.root, repository=BUILDS, emit=self.outputs.update,
                  tool_factory=self.tools, **inputs)
        self.assertEqual(1, len(self.installations))
        self.assertEqual(3, sum(call[0] == "yaml" for call in self.tool_calls))
        self.assertEqual(1, sum(call[0] == "commitlint" for call in self.tool_calls))
        self.workspace.write(state.SAMPLE_ROOT + "/extensionless",
                             "<Project><ItemGroup><PackageReference NoWarn='NU1903'/></ItemGroup></Project>")
        self.workspace.commit()
        with self.assertRaisesRegex(state.ExpectedStateError, "extensionless.*NoWarn"):
            guard.run(self.workspace.root, repository=BUILDS, emit=self.outputs.update,
                      tool_factory=self.tools, **inputs)
        self.assertEqual("false", self.outputs["drift"])

    def test_builds_root_bypasses_new_checks_even_with_invalid_action_and_audit_blobs(self):
        self.actions()
        self.workspace.write(".github/actions/dormant/action.yml", "invalid: [")
        self.workspace.write("NoExtension", "<Project><NoWarn>NU1903</NoWarn></Project>")
        self.workspace.commit()
        self.assertIsNone(guard.run(self.workspace.root, repository=BUILDS,
                                   emit=self.outputs.update, tool_factory=self.tools))
        self.assertEqual([], self.installations)
        self.assertEqual([], self.tool_calls)
        self.assertEqual("false", self.outputs["drift"])

    def test_matching_none_runs_dormant_action_audit_and_commit_checks(self):
        config = configuration(solution="none")
        for repository, path in ((self.workspace, ".github/hexalith-ci.json"),
                                 (self.delivered, "rendered/Fixture/.github/hexalith-ci.json")):
            repository.write(path, json.dumps(config))
            repository.commit()
        self.delivered.command("branch", "-f", "delivered/Fixture", "HEAD")
        self.workspace.write(".github/actions/dormant/action.yaml", COMPOSITE)
        self.workspace.commit()
        self.run_guard()
        self.assertEqual(["yaml", "commitlint"], [call[0] for call in self.tool_calls])
        self.workspace.write("NoExtension", "<Project><NuGetAuditSuppress Include='advisory'/></Project>")
        self.workspace.commit()
        with self.assertRaisesRegex(state.ExpectedStateError, "NoExtension.*NuGetAuditSuppress"):
            self.run_guard()
        self.assertEqual("false", self.outputs["drift"])


if __name__ == "__main__":
    unittest.main()
