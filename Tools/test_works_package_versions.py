"""Check the shared catalog against read-only Works CPM wrappers using MSBuild evaluation."""

from __future__ import annotations

import collections
import json
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import escape


PINS = {
    "Microsoft.Build": "18.9.6",
    "Microsoft.Build.Framework": "18.9.6",
    "Microsoft.Build.Locator": "1.11.2",
}
CATALOG = Path(__file__).resolve().parents[1] / "Props/Directory.Packages.props"
CATALOG_PINS = {
    item.attrib["Include"]: item.attrib["Version"]
    for item in ET.parse(CATALOG).iter("PackageVersion")
    if item.attrib.get("Include") in PINS
}


class WorksPackageVersionTests(unittest.TestCase):
    """Protect uniqueness, ownership, unchanged pins, and explicit catalog selection."""

    def test_registry_version_requires_explicit_binding(self) -> None:
        packages = ("Hexalith.Works.Contracts", "Hexalith.Works.Server")
        catalog = ET.parse(CATALOG)
        declarations = collections.Counter(item.get("Include") for item in catalog.iter("PackageVersion"))
        for package in packages:
            self.assertEqual(declarations[package], 1, package)

        published = catalog.findtext("PropertyGroup/_HexalithPublishedWorksVersion")
        self.assertTrue(published)
        # A missing registry version must never fall back to the published package.
        for binding, version in [("false", ""), ("false", "9.0.0-rc.1"), ("true", "9.0.0-rc.1"), ("true", "")]:
            with self.subTest(binding=binding, version=version):
                result = subprocess.run(
                    ["dotnet", "msbuild", str(CATALOG), "-nologo", "-getItem:PackageVersion",
                     f"-p:WorksRegistryPackageBinding={binding}", f"-p:HexalithWorksVersion={version}"],
                    cwd=CATALOG.parents[1], capture_output=True, text=True, timeout=60, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                items = json.loads(result.stdout)["Items"]["PackageVersion"]
                for package in packages:
                    versions = [item["Version"] for item in items if item["Identity"] == package]
                    self.assertEqual(versions, [version if binding == "true" else published], package)

    def test_evaluated_wrapper_compatibility(self) -> None:
        with tempfile.TemporaryDirectory(prefix="works-package-versions-") as temporary:
            root = Path(temporary)
            works = root / "renamed-checkout"
            other = root / "other-consumer"
            works.mkdir()
            other.mkdir()
            (works / "Hexalith.Works.slnx").write_text("<Solution />", encoding="utf-8")
            shared_import = f'<Import Project="{escape(str(CATALOG))}" />'
            local_pins = "".join(
                f'<PackageVersion Include="{name}" Version="{version}" />'
                for name, version in PINS.items()
            )
            wrapper = works / "Directory.Packages.props"
            wrapper.write_text(
                f"<Project>{shared_import}<ItemGroup>{local_pins}</ItemGroup></Project>",
                encoding="utf-8",
            )
            alternate = other / "Directory.Packages.props"
            alternate.write_text(f"<Project>{shared_import}</Project>", encoding="utf-8")
            projects = {}
            for owner, name in [(works, "Hexalith.Works.Contracts"), (works, "Consumer"),
                                (other, "Hexalith.Workshop")]:
                directory = owner / "tests" / name
                directory.mkdir(parents=True)
                project = directory / f"{name}.proj"
                project.write_text(
                    '<Project><Import Project="$(DirectoryPackagesPropsPath)" /></Project>',
                    encoding="utf-8",
                )
                projects[name] = project

            cases = [
                (name, configuration, mode, str(wrapper), wrapper, None)
                for name in ["Hexalith.Works.Contracts", "Consumer"]
                for configuration, mode in [("Debug", "true"), ("Release", "false")]
            ]
            cases += [
                ("Consumer", "Debug", "true", str(works) + "/./Directory.Packages.props", wrapper, None),
                ("Consumer", "Release", "false", str(works) + "/../renamed-checkout/Directory.Packages.props", wrapper, None),
                ("Consumer", "Debug", "true", str(alternate), CATALOG, None),
                ("Hexalith.Workshop", "Debug", "true", str(alternate), CATALOG, None),
                ("Consumer", "Debug", "true", str(wrapper), wrapper, "3.130.0"),
            ]
            for name, configuration, mode, selected, expected_owner, version in cases:
                with self.subTest(project=name, configuration=configuration, selected=selected, version=version):
                    command = [
                        "dotnet", "msbuild", str(projects[name]), "-nologo",
                        f"-p:Configuration={configuration}",
                        f"-p:UseHexalithProjectReferences={mode}",
                        f"-p:DirectoryPackagesPropsPath={selected}",
                        "-getProperty:HexalithEventStoreVersion", "-getItem:PackageVersion",
                    ]
                    if version:
                        command.append(f"-p:HexalithEventStoreVersion={version}")
                    result = subprocess.run(command, cwd=CATALOG.parents[1], capture_output=True,
                                            text=True, timeout=60, check=False)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    evaluated = json.loads(result.stdout)
                    items = evaluated["Items"]["PackageVersion"]
                    counts = collections.Counter(item["Identity"].casefold() for item in items)
                    self.assertTrue(all(count == 1 for count in counts.values()), counts)
                    for package, pin in PINS.items():
                        item, = [item for item in items if item["Identity"] == package]
                        # The older Works wrapper owns its compatibility pins; unrelated
                        # consumers receive the current shared catalog's versions.
                        expected = CATALOG_PINS[package] if expected_owner == CATALOG else pin
                        self.assertEqual(item["Version"], expected)
                        self.assertEqual(Path(item["DefiningProjectFullPath"]).resolve(), expected_owner)
                    if version:
                        self.assertEqual(evaluated["Properties"]["HexalithEventStoreVersion"], version)
                        eventstore = [item for item in items if item["Identity"].startswith("Hexalith.EventStore.")]
                        self.assertTrue(eventstore)
                        self.assertTrue(all(item["Version"] == version for item in eventstore))


if __name__ == "__main__":
    unittest.main()
