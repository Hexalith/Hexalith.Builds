"""Exercise the same Markdown cases as the offline Docs checker and the stage-3 boundary."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

LIB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LIB))
import ci_pipeline
import readme_samples as samples


def make_nupkg(path: Path, package_id: str, version: str, readme: str | None, member: str = "README.md"):
    with ZipFile(path, "w") as zf:
        readme_xml = f"<readme>{member}</readme>" if member else ""
        zf.writestr(
            f"{package_id}.nuspec",
            f'<?xml version="1.0" encoding="utf-8"?>'
            f'<package xmlns="http://schemas.microsoft.com/packaging/2013/05/nuspec.xsd">'
            f"<metadata><id>{package_id}</id><version>{version}</version>{readme_xml}</metadata>"
            f"</package>",
        )
        if readme is not None and member:
            zf.writestr(member, readme)


class VerifyReadmeSamplesTests(unittest.TestCase):
    def test_extracts_root_use_the_package_with_install_prose_types_program_and_trailing_prompt(self):
        md = """# Demo

## Quickstart

### Use the package

Install the packages first:

```sh
dotnet new console --name DemoApp
dotnet add package Demo.Core
dotnet add package Demo.Extras
```

Define a model record:

```csharp
namespace DemoApp;
public record Widget(string Name);
```

Run the program:

```csharp
using DemoApp;
Console.WriteLine(new Widget("Gear").Name);
```

Expected output:

```text
Gear
```

Or ask an agent:

```text
You are running a Hexalith quickstart.
Install Demo.Core and run the example.
```

## License
MIT
"""
        groups = samples.extract_samples(md, source_file="README.md", is_root=True)
        self.assertEqual(len(groups), 1)
        group = groups[0]
        self.assertEqual(group.section, "Use the package")
        self.assertEqual(group.install_packages, ("Demo.Core", "Demo.Extras"))
        self.assertEqual(group.consumer_name, "DemoApp")
        self.assertEqual(len(group.type_blocks), 1)
        self.assertIn("public record Widget", group.type_blocks[0].content)
        self.assertIn("Console.WriteLine", group.program_block.content)
        self.assertEqual(group.expected_output, "Gear")
        self.assertTrue(group.has_prompt)

    def test_extracts_package_usage_section_and_custom_section_override(self):
        pkg_md = """# Demo.Core

## Usage

```csharp
Console.WriteLine("ready");
```

```text
ready
```
"""
        groups = samples.extract_samples(pkg_md, source_file="src/Demo.Core/README.md", is_root=False)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].section, "Usage")
        self.assertEqual(groups[0].type_blocks, ())
        self.assertEqual(groups[0].expected_output, "ready")

        custom_md = """# Demo.Core

## Quick Start

```csharp
Console.WriteLine("custom");
```

```text
custom
```
"""
        custom = samples.extract_samples(custom_md, is_root=True, section="## Quick Start")
        self.assertEqual(custom[0].expected_output, "custom")

    def test_rejects_prompt_directly_after_csharp_and_prompt_before_csharp(self):
        prompt_after_csharp = """### Use the package

```csharp
Console.WriteLine("hi");
```

```text
You are running a Hexalith quickstart.
Run the code above.
```
"""
        with self.assertRaises(samples.SampleError) as caught:
            samples.extract_samples(prompt_after_csharp, is_root=True)
        self.assertEqual(caught.exception.rule, "D-PROMPT")

        prompt_before_csharp = """### Use the package

```text
You are running a Hexalith quickstart.
Do this first.
```

```csharp
Console.WriteLine("hi");
```

```text
hi
```
"""
        with self.assertRaises(samples.SampleError) as caught2:
            samples.extract_samples(prompt_before_csharp, is_root=True)
        self.assertEqual(caught2.exception.rule, "D-PROMPT")

    def test_rejects_wrong_fence_missing_text_extra_text_empty_text_or_missing_section(self):
        cases = [
            (
                "wrong-fence-between-csharp-and-text",
                "### Use the package\n```csharp\nConsole.WriteLine(1);\n```\n```json\n{\"a\":1}\n```\n```text\n1\n```\n",
                "expected a 'text' output fence",
            ),
            (
                "missing-text-after-csharp",
                "### Use the package\n```csharp\nConsole.WriteLine(1);\n```\n",
                "missing expected-output 'text' block",
            ),
            (
                "two-non-prompt-text-blocks",
                "### Use the package\n```csharp\nConsole.WriteLine(1);\n```\n```text\n1\n```\n```text\n2\n```\n",
                "exactly one 'text' output block",
            ),
            (
                "empty-text-block",
                "### Use the package\n```csharp\nConsole.WriteLine(1);\n```\n```text\n   \n```\n",
                "cannot be empty",
            ),
            (
                "no-csharp-block",
                "### Use the package\n```sh\ndotnet add package Demo\n```\n",
                "no csharp sample block",
            ),
            (
                "missing-section",
                "# Demo\n## Overview\nNothing here.\n",
                "required sample section",
            ),
        ]
        for label, markdown, expected_msg in cases:
            with self.subTest(case=label):
                with self.assertRaises(samples.SampleError) as caught:
                    samples.extract_samples(markdown, is_root=True)
                self.assertEqual(caught.exception.rule, "D-QUICKSTART")
                self.assertIn(expected_msg, str(caught.exception))

    def test_after_output_prompt_fence_duplicate_prompt_reset_and_trailing_install(self):
        non_text_prompt = """### Use the package
```csharp
Console.WriteLine(1);
```
```text
1
```
```markdown
You are running a Hexalith quickstart.
Do the thing.
```
"""
        with self.assertRaises(samples.SampleError) as caught:
            samples.extract_samples(non_text_prompt, is_root=True)
        self.assertEqual(caught.exception.rule, "D-PROMPT")
        self.assertIn("must use a 'text' code fence", str(caught.exception))

        duplicate_prompt = """### Use the package
```csharp
Console.WriteLine(1);
```
```text
1
```
```text
You are running a Hexalith quickstart.
First prompt.
```
```text
You are running a Hexalith quickstart.
Second prompt.
```
"""
        with self.assertRaises(samples.SampleError) as caught2:
            samples.extract_samples(duplicate_prompt, is_root=True)
        self.assertEqual(caught2.exception.rule, "D-PROMPT")
        self.assertIn("at most one", str(caught2.exception))

        multi_sample = """### Use the package
```sh
dotnet new console --name FirstApp
dotnet add package Pkg.One
```
```csharp
Console.WriteLine(1);
```
```text
1
```
```sh
dotnet add package Pkg.Two
```
```csharp
Console.WriteLine(2);
```
```text
2
```
```csharp
Console.WriteLine(3);
```
```text
3
```
"""
        groups = samples.extract_samples(multi_sample, is_root=True)
        self.assertEqual(len(groups), 3)
        self.assertEqual(groups[0].install_packages, ("Pkg.One",))
        self.assertEqual(groups[0].consumer_name, "FirstApp")
        self.assertEqual(groups[1].install_packages, ("Pkg.Two",))
        self.assertEqual(groups[1].consumer_name, "SampleConsumer")
        self.assertEqual(groups[2].install_packages, ())
        self.assertEqual(groups[2].consumer_name, "SampleConsumer")

        trailing_install = """### Use the package
```csharp
Console.WriteLine(1);
```
```text
1
```
```sh
dotnet add package Pkg.Orphan
```
"""
        with self.assertRaises(samples.SampleError) as caught3:
            samples.extract_samples(trailing_install, is_root=True)
        self.assertEqual(caught3.exception.rule, "D-QUICKSTART")
        self.assertIn("trailing install fence", str(caught3.exception))

    def test_scanner_keeps_install_commands_and_prompt_rules_consistent(self):
        for root, title in ((True, "### Use the package"), (False, "## Usage")):
            for command in ("dotnet add package", "dotnet add Demo.csproj package", "dotnet package add"):
                with self.subTest(root=root, command=command):
                    md = f"""<!--
{title}
~~~sh
dotnet add package Hidden
~~~
-->
## Quickstart
{title}
```inline```
~~~sh
# dotnet add package Comment
`dotnet package add Inline`
{command} Demo.Core # dotnet package add Ignore
~~~
~~~csharp
record Demo();
~~~
~~~csharp
Console.WriteLine(1);
~~~
In a command prompt, expect the following.
~~~text
1
~~~
~~~text

{samples.PROMPT_PREFIX}
Run it.
~~~
"""
                    group, = samples.extract_samples(md, is_root=root)
                    self.assertEqual(group.install_packages, ("Demo.Core",))
                    self.assertTrue(group.has_prompt)
                    self.assertEqual(len(group.type_blocks), 1)
                    self.assertEqual(group.expected_output, "1")
                    for bad in (md.replace(samples.PROMPT_PREFIX, samples.PROMPT_PREFIX + " More"),
                                md.replace("~~~text\n1\n~~~\n", ""), md.rstrip()[:-3]):
                        with self.assertRaises(samples.SampleError):
                            samples.extract_samples(bad, is_root=root)


SAMPLE = """### Use the package
~~~sh
dotnet package add A
~~~
~~~csharp
Console.WriteLine(42);
~~~
~~~text
42
~~~
"""


class StageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.sdk = self.root / "global.json"
        self.sdk.write_text('{"sdk":{"version":"11.0.100"}}')
        self.source = self.root / "README.md"
        self.source.write_text(SAMPLE)
        self.document = {"solution": "Fixture.slnx", "docs": "warn"}
        self.prepared = ci_pipeline.PreparedConfig(self.root, self.root, self.document, "Fixture.slnx", "global.json", ())

    def test_unit_gate_and_failed_sample_no_hook_success(self):
        with patch.object(samples, "execute") as launch:
            ci_pipeline.run_readme_samples(self.prepared)
            self.document["readmeSamples"] = False
            ci_pipeline.run_readme_samples(self.prepared)
            launch.assert_not_called()
            self.document["readmeSamples"] = True
            ci_pipeline.run_readme_samples(self.prepared, tfm="net11.0")
            launch.assert_called_once_with(self.prepared, tfm="net11.0")
            launch.side_effect = ci_pipeline.PipelineError("bad output")
            with self.assertRaisesRegex(ci_pipeline.PipelineError, "bad output"):
                ci_pipeline.run_readme_samples(self.prepared)

    def test_other_frameworks_and_sdk_majors_fail_before_pack(self):
        with patch.object(samples, "pack") as pack:
            for tfm in ("net10.0", "net12.0", "net11.1", ""):
                with self.subTest(tfm=tfm), self.assertRaisesRegex(ci_pipeline.PipelineError, "net11.0"):
                    samples.execute(self.prepared, tfm)
            self.sdk.write_text('{"sdk":{"version":"10.0.404"}}')
            for tfm in (None, "net11.0"):
                with self.subTest(tfm=tfm), self.assertRaisesRegex(ci_pipeline.PipelineError, ".NET 11 SDK"):
                    samples.execute(self.prepared, tfm)
            pack.assert_not_called()

    def test_publisher_sdk_roll_forward_fails_before_pack(self):
        self.sdk.write_text('{"sdk":{"version":"11.0.100","rollForward":"latestMajor"}}')
        for tfm in (None, "net11.0"):
            with self.subTest(tfm=tfm), patch.object(samples, "pack") as pack, \
                    patch.object(samples.product, "run_command", return_value="12.0.100\n") as run:
                with self.assertRaisesRegex(ci_pipeline.PipelineError, "publisher requires the .NET 11 SDK"):
                    samples.execute(self.prepared, tfm)
                self.assertEqual(run.call_args.args[:2], (["dotnet", "--version"], self.root))
                pack.assert_not_called()

    def test_consumer_rejects_sdk_roll_forward_before_restore(self):
        sample, = samples.extract_samples(SAMPLE)
        with patch.object(samples.product, "run_command", return_value="12.0.100\n") as run:
            with self.assertRaisesRegex(ValueError, ".NET 11 SDK"):
                samples.run_consumer_sample(sample, self.root, {"A": "1"}, "net11.0", self.sdk)
            self.assertEqual([call.args[0] for call in run.call_args_list], [["dotnet", "--version"]])

    def test_tool_and_obsolete_notices_are_exempt_but_missing_package_sample_fails(self):
        self.source.write_text("# CLI\n### Use the tool")
        self.assertEqual([], list(samples.samples(self.root, {"CLI": self.source}, {"CLI"})))
        tool = self.root / "tools/README.md"
        tool.parent.mkdir()
        tool.write_text("## Usage\n~~~sh\ndotnet tool install CLI\n~~~")
        self.assertEqual([], list(samples.samples(self.root, {"CLI": tool}, {"CLI"})))
        self.source.write_text("This package is obsolete. Use Hexalith.McpCli instead.")
        self.assertEqual([], list(samples.samples(self.root, {"CLI": self.source}, set())))
        self.source.write_text("# Library")
        with self.assertRaises(samples.SampleError):
            list(samples.samples(self.root, {"Library": self.source}, set()))
        self.source.write_text(SAMPLE)
        page = self.root / "tests" / "README.md"
        page.parent.mkdir()
        page.write_text(SAMPLE.replace("### Use the package", "## Usage"))
        self.assertEqual(["README.md", "tests/README.md"],
                         [group.source_file for group in samples.samples(self.root, {"A": page}, set())])

    def test_distinct_pack_versions_no_restore_no_rebuild_project_and_root_readme(self):
        from release_build import Project
        projects = []
        for name in ("A", "B"):
            path = self.root / f"tests/{name}/{name}.csproj"
            path.parent.mkdir(parents=True)
            path.touch()
            projects.append(Project(str(path.relative_to(self.root)), name, "", "", ()))
        self.document["expectedPackages"] = ["A", "B"]
        page = self.root / "tests/B/README.md"
        page.write_text("## Usage\n~~~csharp\nConsole.WriteLine(1);\n~~~\n~~~text\n1\n~~~")
        versions = set()

        def run(args, root, env, **kwargs):
            if args[1] == "--version":
                return "11.0.101\n"
            self.assertIn("--no-build", args)
            self.assertIn("--no-restore", args)
            self.assertIn("-p:Configuration=Release", args)
            feed = Path(args[args.index("-o")+1])
            version = next(x.partition("=")[-1] for x in args if x.startswith("-p:PackageVersion="))
            versions.add(version)
            name = Path(args[2]).stem
            make_nupkg(feed / f"{name}.{version}.nupkg", name, version,
                       (self.source if name == "A" else page).read_text())

        with patch.object(samples, "discover_projects", return_value=projects), \
                patch.object(samples.product, "run_command", side_effect=run), \
                patch.object(samples, "run_consumer_sample") as consumer:
            samples.execute(self.prepared)
            samples.execute(self.prepared, "net11.0")
            self.assertEqual(2, len(versions))
            self.assertEqual(["net11.0"] * 4,
                             [call.args[3] for call in consumer.call_args_list])
            self.document["expectedPackages"].append("C")
            with self.assertRaisesRegex(ci_pipeline.PipelineError, "missing expected"):
                samples.execute(self.prepared)

    def test_omitted_release_project_never_becomes_an_external_dependency(self):
        from release_build import Project
        for folder in ("tools", "eng"):
            manifest = self.root / folder / "release-packages.json"
            manifest.parent.mkdir()
            rows = [{"id": name, "project": f"tests/{name}.csproj", "assembly": name} for name in "AB"]
            for row in rows:
                path = self.root / row["project"]
                path.parent.mkdir(exist_ok=True)
                path.touch()
            manifest.write_text(json.dumps({"packages": rows}))
            projects = [Project("tests/A.csproj", "A", "", "", ())]
            with patch.object(samples, "discover_projects", return_value=projects), \
                    patch.object(samples.product, "run_command", return_value="11.0.101\n") as run:
                with self.assertRaisesRegex(ci_pipeline.PipelineError, "differ from the release inventory"):
                    samples.execute(self.prepared)
                self.assertEqual([call.args[0] for call in run.call_args_list], [["dotnet", "--version"]])
            manifest.unlink()

    def test_archive_rejects_stale_missing_ambiguous_readme_id_and_version(self):
        path = self.root / "test.nupkg"
        make_nupkg(path, "A", "1", "\ufeff" + SAMPLE.replace("\n", "\r\n"))
        self.assertFalse(samples.archive_readme(path, "A", "1", self.source))
        with ZipFile(path, "a") as z:
            z.writestr("ReadMe.md", SAMPLE)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            samples.archive_readme(path, "A", "1", self.source)
        for args in (("A", "1", None), ("A", "1", SAMPLE.rstrip()), ("B", "1", SAMPLE), ("A", "2", SAMPLE)):
            make_nupkg(path, *args)
            with self.assertRaises(ValueError):
                samples.archive_readme(path, "A", "1", self.source)

    def test_mapping_private_caches_and_output_diff(self):
        sample, = samples.extract_samples(SAMPLE)
        caches = set()
        commands = []

        def run(args, directory, env, **kwargs):
            commands.append(args[1])
            self.assertEqual(kwargs["timeout"], samples.DOTNET_TIMEOUT)
            if args[1] == "--version":
                return "11.0.101\n"
            if args[1] == "restore":
                config = ElementTree.parse(args[args.index("--configfile")+1])
                cache = Path(env["NUGET_PACKAGES"])
                self.assertEqual(str(cache), args[args.index("--packages")+1])
                self.assertEqual([], list(cache.iterdir()))
                self.assertNotIn(cache, caches)
                caches.add(cache)
                self.assertNotIn("RestoreSources", env)
                self.assertNotIn("NUGET_FALLBACK_PACKAGES", env)
                self.assertIsNotNone(config.find("packageSources/clear"))
                self.assertIsNotNone(config.find("fallbackPackageFolders/clear"))
                self.assertEqual({"local-sample-feed": ["A", "B", "D"], "upstream": ["*"]},
                                 {item.get("key"): [p.get("pattern") for p in item]
                                  for item in config.findall("packageSourceMapping/packageSource")})
            return "43\n"

        with patch.dict(os.environ, {"RestoreSources": "outside", "NUGET_FALLBACK_PACKAGES": "outside"}), \
                patch.object(samples.product, "run_command", side_effect=run), patch.object(samples, "verify_assets"):
            for _ in range(2):
                with self.assertRaisesRegex(samples.SampleError, r"-42\n\+43"):
                    samples.run_consumer_sample(sample, self.root, dict.fromkeys("ABD", "1"), "net11.0", self.sdk)
        self.assertEqual(["--version", "restore", "build", "exec"]*2, commands)

    def test_absent_or_substituted_transitive_stops_before_build(self):
        sample, = samples.extract_samples(SAMPLE)
        for transitive in (None, "B/2"):
            def run(args, directory, env, **kwargs):
                if args[1] == "--version":
                    return "11.0.101\n"
                self.assertEqual("restore", args[1])
                cache = Path(env["NUGET_PACKAGES"]) / "a/1"
                cache.mkdir(parents=True)
                (cache / "a.1.nupkg").write_bytes(b"same")
                (cache / ".nupkg.metadata").write_text(json.dumps({"source": str(self.root)}))
                (self.root / "A.1.nupkg").write_bytes(b"same")
                (directory / "obj").mkdir()
                graph = {"A/1": {"type": "package", "dependencies": {"B": "1"}}}
                if transitive:
                    graph[transitive] = {"type": "package"}
                (directory / "obj/project.assets.json").write_text(json.dumps({
                    "libraries": graph, "targets": {"net11.0": graph}}))

            with patch.object(samples.product, "run_command", side_effect=run), self.assertRaisesRegex(
                    ValueError, "missing restored|wrong restored"):
                samples.run_consumer_sample(sample, self.root, dict.fromkeys("ABD", "1"), "net11.0", self.sdk)

    def test_process_timeout_is_a_failure(self):
        with self.assertRaisesRegex(samples.product.ValidationError, "timed out"):
            samples.product.run_command([sys.executable, "-c", "import time; time.sleep(20)"], self.root,
                                        dict(os.environ), timeout=0.1)
