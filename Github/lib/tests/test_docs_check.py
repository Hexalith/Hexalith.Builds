"""Exercise the same README policy used by CI, the local guard and the standalone CLI."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

LIB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LIB))
import ci_pipeline
import docs_check

REPOSITORY = "Example/Package"
BADGE = "![CI](https://github.com/Example/Package/actions/workflows/ci.yml/badge.svg)"


class DocumentationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.readme = self.root / "README.md"
        self.readme.write_text(BADGE + "\n")
        self.workflows = self.root / ".github/workflows"
        self.workflows.mkdir(parents=True)
        (self.workflows / "ci.yml").touch()

    def test_current_workflow_passes_and_other_repositories_and_fences_are_ignored(self):
        self.readme.write_text("\n".join([BADGE.replace("badge.svg", "badge.svg?branch=main"),
                                          BADGE.replace("Example/Package", "Example/Other").replace("ci.yml", "old.yml"),
                                          "```markdown", BADGE.replace("ci.yml", "old.yml"), "```"]))
        self.assertFalse(any(f[2] == "D-BADGE" for f in docs_check.inspect(docs_check.Checkout(self.root, REPOSITORY))))

    def test_reports_root_and_package_at_exact_lines_without_reading_dependency_sources(self):
        package = self.root / "src/libraries/Product"
        package.mkdir(parents=True)
        (package / "Product.csproj").touch()
        (package / "README.md").write_text("line\n" * 150 + BADGE.replace("ci.yml", "missing.yml") + "\n")
        (self.root / "README.md").unlink()
        (self.root / "references").mkdir()
        (self.root / "references/README.md").write_text(BADGE.replace("ci.yml", "old.yml"))
        found = [f for f in docs_check.inspect(docs_check.Checkout(self.root, REPOSITORY)) if f[4]]
        self.assertEqual([("README.md", 1, "D-README"), ("src/libraries/Product/README.md", 151, "D-LENGTH"),
                          ("src/libraries/Product/README.md", 151, "D-BADGE")], [f[:3] for f in found])
        self.assertTrue(all(f[3] for f in found))

    def test_legacy_off_warn_and_fail_have_different_results_for_same_missing_badge(self):
        self.readme.write_text(BADGE.replace("ci.yml", "old.yml"))
        document = {}
        prepared = ci_pipeline.PreparedConfig(self.root, self.root, document, "none", "", ())
        output = StringIO()
        summary = self.root / "summary.md"
        with redirect_stdout(output):
            ci_pipeline.check_documentation(prepared, REPOSITORY)
            document["docs"] = "off"
            ci_pipeline.check_documentation(prepared, REPOSITORY)
            self.assertEqual("", output.getvalue())
            document["docs"] = "warn"
            ci_pipeline.check_documentation(prepared, REPOSITORY, summary=summary)
            finding = json.loads(output.getvalue().splitlines()[0])
            self.assertEqual(("README.md", 1, "D-BADGE"), (finding["file"], finding["line"], finding["rule"]))
            self.assertIn("D-BADGE", summary.read_text())
            document["docs"] = "fail"
            with self.assertRaisesRegex(ci_pipeline.PipelineError, "README checks failed"):
                ci_pipeline.check_documentation(prepared, REPOSITORY)
            self.readme.write_text(BADGE)
            ci_pipeline.check_documentation(prepared, REPOSITORY)

    def test_reusable_prepare_checks_readme_only_modules(self):
        fixtures = json.loads((LIB / "tests/fixtures/contract.json").read_bytes())
        document = next(case["document"] for case in fixtures if case["name"] == "no-solution")
        document["buildsTag"] = "v1.0.0"
        config = self.root / ".github/hexalith-ci.json"
        self.readme.write_text(BADGE.replace("ci.yml", "old.yml"))
        for mode, expected in (("warn", 0), ("fail", 1)):
            with self.subTest(mode=mode):
                document["docs"] = mode
                config.write_text(json.dumps(document))
                result = subprocess.run([sys.executable, "-I", str(LIB / "ci_pipeline.py"), "--phase", "prepare",
                                         "--workspace", str(self.root), "--repository", REPOSITORY],
                                        text=True, capture_output=True)
                self.assertEqual(expected, result.returncode, result.stderr)
                self.assertIn('"rule": "D-BADGE"', result.stdout)

    def test_cli_infers_repository_from_origin_and_refuses_a_stale_local_workflow(self):
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "remote", "add", "origin",
                        "https://github.com/Example/Package.git"], check=True)
        (self.workflows / "ci.yml").unlink()
        result = subprocess.run([sys.executable, "-I", str(LIB / "docs_check.py"), "--root", str(self.root),
                                 "--mode", "fail"], text=True, capture_output=True)
        self.assertEqual(1, result.returncode)
        self.assertEqual("D-BADGE", json.loads(result.stdout.splitlines()[0])["rule"])

    def write(self, file, text):
        path = self.root / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def results(self, mode="fail", **kwargs):
        output = StringIO()
        with redirect_stdout(output):
            passed = docs_check.check(self.root, REPOSITORY, mode, **kwargs)
        records = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertTrue(all(set(r) == {"file", "line", "rule", "level", "hint"} for r in records))
        return passed, records

    def test_checked_page_scope_and_promotion(self):
        self.write("src/server/A.csproj", "")
        for path in ("src/server/README.md", "docs/direct.md", "docs/other.md", "docs/vendor/references/test.md",
                     "_bmad-output/page.md", "references/README.md"):
            self.write(path, "Story 2.4")
        self.readme.write_text("[Guide](docs/direct.md)")
        self.assertTrue(self.results()[0])
        with patch.object(docs_check, "PROMOTED_PLANNING", {"story-id"}):
            passed, records = self.results()
            self.assertFalse(passed)
            self.assertEqual({"docs/direct.md": "fail", "docs/other.md": "report", "src/server/README.md": "fail"},
                             {r["file"]: r["level"] for r in records if r["rule"] == "D-PLANNING"})
            self.write("src/server/README.md", "")
            self.readme.write_text("No links")
            passed, records = self.results()
            self.assertTrue(passed)
            self.assertEqual(2, sum(r["rule"] == "D-PLANNING" for r in records))

    def test_profiles_and_calibrated_visible_patterns(self):
        self.write("docs/overview.md", "[More](more.md)")
        self.write("docs/more.md", "Epic 3")
        self.write("profile/README.md", "Story 1.2\n<!-- Epic 2 -->\n~~~md\nSM-99\n~~~\n`FR-14`")
        self.write("SECURITY.md", "_bmad-output/ actions/runs/99 UJ-12 NFR-1 " + "a"*40)
        self.write(docs_check.CALLER, json.dumps(dict(mode="fail", profile="hub")))
        with patch.object(docs_check, "PROMOTED_PLANNING", {"epic-id"}):
            self.assertFalse(self.results()[0])
        self.write(docs_check.CALLER, json.dumps(dict(mode="fail", profile="org")))
        passed, rows = self.results()
        self.assertTrue(passed)
        self.assertEqual([1, 6], [r["line"] for r in rows if r["file"] == "profile/README.md"])
        self.assertEqual(5, sum(r["file"] == "SECURITY.md" for r in rows))
        self.assertTrue(all(r["rule"] == "D-PLANNING" for r in rows))

    def test_badges_after_html_comments_are_checked_at_their_original_lines(self):
        stale = BADGE.replace("ci.yml", "missing.yml")
        for ending in ("-->", "--!>"):
            with self.subTest(ending=ending):
                self.readme.write_text(f"<!-- {stale}\n{ending} {stale}\n{stale}\n")
                passed, rows = self.results()
                self.assertFalse(passed)
                self.assertEqual([2, 3], [r["line"] for r in rows if r["rule"] == "D-BADGE"])

    def test_builds_enables_its_own_warning_profile(self):
        settings = json.loads((LIB.parents[1] / docs_check.CALLER).read_bytes())
        self.assertEqual(("warn", "module"), (settings["mode"], settings["profile"]))

    def test_community_pages_are_advisory_outside_the_organization(self):
        self.write(".github/SECURITY.md", "Story 12")
        with patch.object(docs_check, "PROMOTED_PLANNING", {"story-id"}):
            passed, rows = self.results()
            self.assertTrue(passed)
            self.assertEqual(["report"], [r["level"] for r in rows if r["rule"] == "D-PLANNING"])
            self.write(docs_check.CALLER, json.dumps(dict(mode="fail", profile="org")))
            passed, rows = self.results()
            self.assertFalse(passed)
            self.assertIn("profile/README.md", {r["file"] for r in rows if r["rule"] == "D-README"})

    def test_rejects_bad_self_refs_escapes_missing_paths_and_bad_fragments(self):
        self.write("docs/page.md", "# A & B\n# A & B\n")
        urls = [f"https://{host}/Example/Package/{kind}{ref}/docs/page.md#a%2D-b-1"
                for host, kind in (("github.com", "blob/"), ("github.com", "raw/"), ("raw.githubusercontent.com", ""))
                for ref in ("main", "refs/heads/main")]
        urls += ["https://github.com/Example/Package/tree/refs/heads/main/docs", "#test"]
        bad = ["../outside", "missing", "docs/page.md#gone", urls[0].replace("/main/", "/refs/tags/main/"),
               urls[4].replace("/main/", "/dev/"), "%2e%2e/outside", "docs/link/README.md"]
        (self.root / "docs/link").symlink_to(self.root)
        self.readme.write_text("# Test\n" + "\n".join(f"[Test]({url})" for url in urls + bad))
        self.assertEqual(list(range(len(urls)+2, len(urls+bad)+2)),
                         [r["line"] for r in self.results()[1] if r["rule"] == "D-LINK"])

    def test_mechanical_rules_remain_advisory(self):
        self.write(".github/README.md", "Override")
        self.write("CONTRIBUTING.md", "Local")
        self.write("global.json", '{"sdk":{"version":"11.0.100"}}')
        self.write(".devcontainer/devcontainer.json", '{"image":"mcr.microsoft.com/dotnet/sdk:10.0.100"}')
        self.readme.write_text("# Test\n" + "a"*120 + ".\n## Quickstart\n### Run it\n" + "x\n"*31
                               + "## What it does and who it's for\n" + "x\n"*6
                               + "<br>\n![Logo](https://bad.example/logo)\n[Guide](local)\n"
                               + "![Logo](https://img.shields.io/badge/license-MIT)\n"
                               + "~~~prompt\nRun\n~~~\n## Changelog")
        passed, rows = self.results()
        self.assertTrue(passed)
        self.assertEqual([35, 42], [r["line"] for r in rows if r["rule"] == "D-LENGTH"])
        self.assertEqual([43, 44, 45], [r["line"] for r in rows if r["rule"] == "D-RENDER"])
        self.assertTrue({"D-README", "D-IDENTITY", "D-LOCATION", "D-PREREQUISITES", "D-RENDER",
                         "D-COMMUNITY", "D-PROMPT", "D-LINK"} <= {r["rule"] for r in rows})
        self.assertTrue(all(r["level"] == "report" for r in rows))

    def test_only_exact_verified_pins_in_authorized_settings_suppress(self):
        sha = "a"*40
        workflow = (f"steps:\n  - uses: actions/checkout@{sha} # pin\n"
                    + "    with:\n      uses: actions/checkout@" + "b"*40 + "\n"
                    + "  - run: |\n      uses: actions/checkout@" + "b"*40)
        self.write(".github/workflows/ci.yml", workflow)
        self.readme.write_text(sha + "\n" + "b"*40 + "\n" + BADGE.replace("ci.yml", "missing.yml"))
        entry = dict(file="README.md", rule="D-PLANNING", match=sha, reason="Pin")
        self.write(docs_check.CALLER, json.dumps(dict(mode="warn", profile="module", suppressions=[entry])))
        summary = self.root / "summary"
        self.assertIn("D-ENFORCEMENT", {r["rule"] for r in self.results()[1]})
        checkout = docs_check.Checkout(self.root, REPOSITORY)
        checkout.actions.add(".github/workflows/ci.yml")
        with patch.object(docs_check, "git", return_value=subprocess.CompletedProcess([], 0, stdout=workflow)):
            self.assertEqual({sha}, checkout.pins())
        pins = patch.object(docs_check.Checkout, "pins", return_value={sha})
        pins.start()
        self.addCleanup(pins.stop)
        passed, records = self.results(summary=summary)
        self.assertTrue(passed)
        self.assertIn("1 suppressed", summary.read_text())
        self.assertEqual([2], [r["line"] for r in records if r["rule"] == "D-PLANNING"])
        for bad in (dict(match=sha[:12]), dict(match="b"*40), dict(rule="D-BADGE"), dict(reason=" "), dict(file="other.md")):
            passed, records = self.results(managed={"docs":"fail", "docsSuppressions":[entry | bad]})
            self.assertFalse(passed)
            self.assertIn("D-ENFORCEMENT", {r["rule"] for r in records})
            self.assertIn("D-BADGE", {r["rule"] for r in records})
            self.assertEqual([1, 2], [r["line"] for r in records if r["rule"] == "D-PLANNING"])

    def test_summary_is_byte_bounded_and_stdout_is_complete(self):
        summary = self.root / "summary"
        self.readme.write_text("Story 1 " * 4000)
        passed, records = self.results(summary=summary)
        self.assertTrue(passed)
        self.assertEqual(4000, sum(r["rule"] == "D-PLANNING" for r in records))
        self.assertLess(summary.stat().st_size, 256*1024)
        self.assertIn("Preview truncated", summary.read_text())
        summary.unlink()
        self.readme.write_text("# Intro")
        self.results(summary=summary)
        self.assertNotIn("truncated", summary.read_text())

    def test_committed_own_ci_settings_and_gitlink_are_authoritative(self):
        (self.root / ".git").mkdir()
        sha = "1" * 40
        self.readme.write_text(sha + "\n" + BADGE.replace("ci.yml", "gone.yml"))
        entry = dict(file="README.md", rule="D-PLANNING", match=sha, reason="Pinned dependency")
        config = "\ufeff" + json.dumps(dict(mode="fail", profile="module", suppressions=[entry]))
        self.write(docs_check.CALLER, '{"mode":"off"}')

        def committed(root, *args):
            responses = {
                ("ls-tree", "-r", "-z", "HEAD"): f"160000 commit {sha}\treferences/Product\0",
                ("ls-tree", "HEAD", "--", docs_check.CALLER): "100644 blob " + "2"*40,
                ("cat-file", "blob", "HEAD:" + docs_check.CALLER): config,
            }
            return subprocess.CompletedProcess(args, 0, stdout=responses[args])

        with patch.object(docs_check, "git", side_effect=committed):
            prepared = ci_pipeline.PreparedConfig(self.root, self.root, {"docs": "off"}, "none", "", ())
            self.readme.write_text(self.readme.read_text().replace(REPOSITORY, ci_pipeline.BUILDS_REPOSITORY))
            output = StringIO()
            with redirect_stdout(output), self.assertRaises(ci_pipeline.PipelineError):
                ci_pipeline.check_documentation(prepared, ci_pipeline.BUILDS_REPOSITORY)
            self.assertNotIn("D-PLANNING", output.getvalue())
            self.assertIn("D-BADGE", output.getvalue())

    def test_valid_module_and_exact_container_tag(self):
        self.write("LICENSE", "MIT License\n")
        self.write("global.json", '{"sdk":{"version":"11.0.100"}}')
        path = ".devcontainer/devcontainer.json"
        image = '{"image":"mcr.microsoft.com/devcontainers/dotnet:3.0.1-11.0-resolute"}'
        self.write(path, image)
        self.readme.write_text(f"""# Example

A simple library.

{BADGE}

## What it does and who it's for

Compute totals.

## Quickstart

### Use the package

~~~csharp
Console.WriteLine(1);
~~~
~~~text
1
~~~
~~~text
You are running a Hexalith quickstart.
~~~

## Packages

| Package | Purpose |
| --- | --- |
| [Example](https://www.nuget.org/packages/Example) | Compute totals. |

## Documentation

[Start](#quickstart)

## Part of Hexalith

[Organization](https://github.com/Hexalith)

## Contributing

See the development guide.

## License

MIT
""")
        self.assertEqual((True, []), self.results())
        self.write(path, image.replace("11.0-", "10.0-"))
        self.assertEqual(["D-PREREQUISITES"], [r["rule"] for r in self.results()[1]])
        self.readme.write_text(self.readme.read_text().replace("### Use the package", "### Install")
                               .replace("https://www.nuget.org/packages/Example", "https://example.com"))
        self.assertEqual({"D-PACKAGE", "D-QUICKSTART", "D-PREREQUISITES"}, {r["rule"] for r in self.results()[1]})
