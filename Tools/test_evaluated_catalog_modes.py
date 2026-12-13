"""Keep packaged catalog snapshots independent from actual source-project inspection."""
from pathlib import Path
import os
import runpy
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from evaluated_catalog import conditioned_catalog_project_names, evaluate_catalog, project_sdk_selections
from runtime_toolchain_v2 import inventory

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "Props/Directory.Packages.props"


class EvaluatedCatalogModeTests(unittest.TestCase):
    def test_inventory_applies_imported_equals_selector_to_exact_consumer(self):
        api = SimpleNamespace(**runpy.run_path(str(ROOT / "Tools/validate-runtime-toolchain-evidence.py")))
        package = "Hexalith.EventStore.Client"
        with tempfile.TemporaryDirectory(prefix="catalog-inventory-") as directory:
            root = Path(directory)
            catalog_dir = root / "references/Hexalith.Builds/Props"
            catalog_dir.mkdir(parents=True)
            (catalog_dir / "Directory.Packages.props").write_text(f"""<Project>
  <PropertyGroup><HexalithEventStoreVersion>5.0.0</HexalithEventStoreVersion></PropertyGroup>
  <Import Project="Retained.props" Condition="'$(UseHexalithProjectReferences)' == 'false'" />
  <ItemGroup><PackageVersion Include="{package}" Version="$(HexalithEventStoreVersion)" /></ItemGroup>
</Project>""")
            (catalog_dir / "Retained.props").write_text("""<Project>
  <PropertyGroup Condition="$(MSBuildProjectName.Equals('_Legacy Consumer'))">
    <HexalithEventStoreVersion>4.2.0</HexalithEventStoreVersion>
  </PropertyGroup>
  <PropertyGroup Condition="'$(MSBuildProjectName)' == 'Quoted.Consumer'">
    <HexalithEventStoreVersion>4.2.1</HexalithEventStoreVersion>
  </PropertyGroup>
</Project>""")
            consumers = root / "Consumers"
            retained = "Consumers/retained/_Legacy Consumer.csproj"
            current = "Consumers/current/_legacy Consumer.csproj"
            quoted = "Consumers/quoted/quoted.Consumer.csproj"
            for relative in (retained, current, quoted):
                project = root / relative
                project.parent.mkdir(parents=True)
                project.write_text(f'<Project><ItemGroup><PackageReference Include="{package}" /></ItemGroup></Project>')
            subprocess.run(["git", "init", "--quiet", str(consumers)], check=True)
            baseline = {
                "consumerInventory": {
                    "roots": ["Consumers"],
                    "unqualifiedExclusions": [
                        {"path": retained, "package": package, "version": "4.2.0"},
                        {"path": quoted, "package": package, "version": "4.2.1"},
                    ],
                    "fileBasedAppHosts": [],
                },
                "qualification": {"eventStorePackageVersion": "5.0.0"},
            }
            self.assertEqual([
                {"path": current, "pins": [{"package": package, "version": "5.0.0", "qualified": True}]},
                {"path": quoted, "pins": [{"package": package, "version": "4.2.1", "qualified": False}]},
                {"path": retained, "pins": [{"package": package, "version": "4.2.0", "qualified": False}]},
            ], inventory(api, root, baseline))

    def test_inventory_discovers_startswith_conditioned_import_consumers(self):
        api = SimpleNamespace(**runpy.run_path(str(ROOT / "Tools/validate-runtime-toolchain-evidence.py")))
        package = "Hexalith.EventStore.Client"
        with tempfile.TemporaryDirectory(prefix="catalog-startswith-import-") as directory:
            root = Path(directory)
            catalog_dir = root / "references/Hexalith.Builds/Props"
            catalog_dir.mkdir(parents=True)
            catalog = catalog_dir / "Directory.Packages.props"
            catalog.write_text(f"""<Project>
  <PropertyGroup><HexalithEventStoreVersion>5.0.0</HexalithEventStoreVersion></PropertyGroup>
  <Import Project="$(MSBuildThisFileDirectory)nested.props" Condition="$(MSBuildProjectName.StartsWith('Nested.'))" />
  <ItemGroup><PackageVersion Include="{package}" Version="$(HexalithEventStoreVersion)" /></ItemGroup>
</Project>""")
            (catalog_dir / "nested.props").write_text("""<Project>
  <PropertyGroup Condition="$(MSBuildProjectName.Equals('Nested.Legacy'))">
    <HexalithEventStoreVersion>4.2.0</HexalithEventStoreVersion>
  </PropertyGroup>
</Project>""")
            self.assertEqual({"Nested.Legacy"}, conditioned_catalog_project_names(catalog))

            consumers = root / "Consumers"
            legacy = "Consumers/legacy/Nested.Legacy.csproj"
            nested_current = "Consumers/current/Nested.Current.csproj"
            default_app = "Consumers/default/Default.App.csproj"
            for relative in (legacy, nested_current, default_app):
                project = root / relative
                project.parent.mkdir(parents=True)
                project.write_text(f'<Project><ItemGroup><PackageReference Include="{package}" /></ItemGroup></Project>')
            subprocess.run(["git", "init", "--quiet", str(consumers)], check=True)
            baseline = {
                "consumerInventory": {
                    "roots": ["Consumers"],
                    "unqualifiedExclusions": [
                        {"path": legacy, "package": package, "version": "4.2.0"},
                    ],
                    "fileBasedAppHosts": [],
                },
                "qualification": {"eventStorePackageVersion": "5.0.0"},
            }
            self.assertEqual([
                {"path": nested_current, "pins": [{"package": package, "version": "5.0.0", "qualified": True}]},
                {"path": default_app, "pins": [{"package": package, "version": "5.0.0", "qualified": True}]},
                {"path": legacy, "pins": [{"package": package, "version": "4.2.0", "qualified": False}]},
            ], inventory(api, root, baseline))

    def test_conditioned_catalog_project_names_walks_import_groups_chains_cycles_and_skips_unresolvable(self):
        package = "Hexalith.EventStore.Client"
        with tempfile.TemporaryDirectory(prefix="catalog-import-graph-") as directory:
            root = Path(directory)
            (root / "grouped").mkdir()
            (root / "chain/deep").mkdir(parents=True)
            (root / "subdir").mkdir()

            catalog = root / "Directory.Packages.props"
            catalog.write_text(f"""<Project>
  <PropertyGroup><HexalithEventStoreVersion>5.0.0</HexalithEventStoreVersion></PropertyGroup>
  <ImportGroup Condition="$(MSBuildProjectName.StartsWith('Grouped.'))">
    <Import Project="grouped\\selector.props" />
  </ImportGroup>
  <Import Project="chain/entry.props" />
  <Import Project="cycle-a.props" Condition="$(MSBuildProjectName.StartsWith('Cycle.'))" />
  <Import Project="Sdk.props" Sdk="Microsoft.NET.Sdk" Condition="false" />
  <Import Project="fragments/*.props" Condition="$(MSBuildProjectName.StartsWith('Skip.'))" />
  <Import Project="fragments/item?.props" Condition="$(MSBuildProjectName.StartsWith('Skip.'))" />
  <Import Project="$(UnknownCatalogDir)extra.props" Condition="$(MSBuildProjectName.StartsWith('Skip.'))" />
  <Import Project="missing.props" Condition="$(MSBuildProjectName.StartsWith('Skip.'))" />
  <Import Project="subdir" Condition="$(MSBuildProjectName.StartsWith('Skip.'))" />
  <ItemGroup><PackageVersion Include="{package}" Version="$(HexalithEventStoreVersion)" /></ItemGroup>
</Project>""")
            (root / "grouped/selector.props").write_text("""<Project>
  <PropertyGroup Condition="$(MSBuildProjectName.Equals('Grouped.Legacy'))">
    <HexalithEventStoreVersion>4.1.0</HexalithEventStoreVersion>
  </PropertyGroup>
</Project>""")
            (root / "chain/entry.props").write_text("""<Project>
  <Import Project="$(MSBuildThisFileDirectory)deep\\branch.props" Condition="$(MSBuildProjectName.StartsWith('Chain.'))" />
</Project>""")
            (root / "chain/deep/branch.props").write_text("""<Project>
  <Import Project="../leaf.props" />
</Project>""")
            (root / "chain/leaf.props").write_text("""<Project>
  <PropertyGroup Condition="'$(MSBuildProjectName)' == 'Chain.Target'">
    <HexalithEventStoreVersion>4.3.0</HexalithEventStoreVersion>
  </PropertyGroup>
</Project>""")
            (root / "cycle-a.props").write_text("""<Project>
  <Import Project="cycle-b.props" />
  <Import Project="$(MSBuildThisFileDirectory)cycle-a.props" />
</Project>""")
            (root / "cycle-b.props").write_text("""<Project>
  <Import Project="cycle-a.props" />
  <Import Project="Directory.Packages.props" />
  <PropertyGroup Condition="'$(MSBuildProjectName)' == 'Cycle.Member'">
    <HexalithEventStoreVersion>4.4.0</HexalithEventStoreVersion>
  </PropertyGroup>
</Project>""")

            self.assertEqual(
                {"Grouped.Legacy", "Chain.Target", "Cycle.Member"},
                conditioned_catalog_project_names(catalog),
            )
            _, grouped_versions = evaluate_catalog(catalog, consumer_project_name="Grouped.Legacy")
            _, chain_versions = evaluate_catalog(catalog, consumer_project_name="Chain.Target")
            _, unmatched_versions = evaluate_catalog(catalog, consumer_project_name="Grouped.Current")
            self.assertEqual("4.1.0", grouped_versions[package])
            self.assertEqual("4.3.0", chain_versions[package])
            self.assertEqual("5.0.0", unmatched_versions[package])

    def test_inactive_non_xml_and_property_expanded_imports_with_startswith_child(self):
        api = SimpleNamespace(**runpy.run_path(str(ROOT / "Tools/validate-runtime-toolchain-evidence.py")))
        package = "Hexalith.EventStore.Client"
        with tempfile.TemporaryDirectory(prefix="catalog-expanded-import-") as directory:
            root = Path(directory)
            catalog_dir = root / "references/Hexalith.Builds/Props"
            (catalog_dir / "sub").mkdir(parents=True)
            (catalog_dir / "not-xml.txt").write_text("<<< not valid xml >>>")
            (catalog_dir / "false-disabled.props").write_text("""<Project>
  <PropertyGroup Condition="'$(MSBuildProjectName)' == 'Disabled.ShouldNotDiscover'">
    <HexalithEventStoreVersion>1.0.0</HexalithEventStoreVersion>
  </PropertyGroup>
</Project>""")
            catalog = catalog_dir / "Directory.Packages.props"
            catalog.write_text(f"""<Project>
  <PropertyGroup>
    <ImportSubDir>sub</ImportSubDir>
    <HexalithEventStoreVersion>5.0.0</HexalithEventStoreVersion>
  </PropertyGroup>
  <Import Project="$(MSBuildThisFileDirectory)not-xml.txt" Condition="'$(InactiveImportFlag)' == 'true'" />
  <Import Project="$(MSBuildThisFileDirectory)false-disabled.props" Condition="false" />
  <Import Project="$(MSBuildThisFileDirectory)$(ImportSubDir)/expanded.props" />
  <ItemGroup>
    <PackageVersion Include="{package}" Version="$(HexalithEventStoreVersion)" />
  </ItemGroup>
</Project>""")
            (catalog_dir / "sub/expanded.props").write_text("""<Project>
  <Import Project="$(MSBuildThisFileDirectory)nested.props" Condition="$(MSBuildProjectName.StartsWith('Expanded.'))" />
</Project>""")
            (catalog_dir / "sub/nested.props").write_text("""<Project>
  <PropertyGroup Condition="$(MSBuildProjectName.Equals('Expanded.Legacy', System.StringComparison.Ordinal))">
    <HexalithEventStoreVersion>4.2.0</HexalithEventStoreVersion>
  </PropertyGroup>
</Project>""")
            self.assertEqual({"Expanded.Legacy"}, conditioned_catalog_project_names(catalog))

            consumers = root / "Consumers"
            legacy = "Consumers/legacy/Expanded.Legacy.csproj"
            current = "Consumers/current/Expanded.Current.csproj"
            default_app = "Consumers/default/Default.App.csproj"
            for relative in (legacy, current, default_app):
                project = root / relative
                project.parent.mkdir(parents=True)
                project.write_text(f'<Project><ItemGroup><PackageReference Include="{package}" /></ItemGroup></Project>')
            subprocess.run(["git", "init", "--quiet", str(consumers)], check=True)
            baseline = {
                "consumerInventory": {
                    "roots": ["Consumers"],
                    "unqualifiedExclusions": [
                        {"path": legacy, "package": package, "version": "4.2.0"},
                    ],
                    "fileBasedAppHosts": [],
                },
                "qualification": {"eventStorePackageVersion": "5.0.0"},
            }
            self.assertEqual([
                {"path": current, "pins": [{"package": package, "version": "5.0.0", "qualified": True}]},
                {"path": default_app, "pins": [{"package": package, "version": "5.0.0", "qualified": True}]},
                {"path": legacy, "pins": [{"package": package, "version": "4.2.0", "qualified": False}]},
            ], inventory(api, root, baseline))

    def test_named_consumers_use_the_current_package_families(self):
        _, baseline = evaluate_catalog(CATALOG)
        for name in ("Hexalith.Timesheets", "Hexalith.Parties", "Hexalith.Platform.EventStoreHost",
                     "Hexalith.Builds.Module.EventStoreHost", "Hexalith.FrontComposer.Shell", "Unrelated"):
            with self.subTest(name=name), patch.dict(os.environ, {"UseHexalithProjectReferences": "true"}):
                properties, versions = evaluate_catalog(CATALOG, consumer_project_name=name)
                expected = baseline
                if name == "Hexalith.Platform.EventStoreHost":
                    expected = baseline | {"Hexalith.Platform.TestExtension": "2.2.5"}
                self.assertEqual(expected, versions)
                self.assertEqual(properties["HexalithEventStoreVersion"], versions["Hexalith.EventStore.Client"])

    def test_project_sdk_inspection_preserves_its_source_context(self):
        with tempfile.TemporaryDirectory(prefix="catalog-source-inspection-") as directory:
            root = Path(directory)
            (root / "Directory.Build.props").write_text("""<Project><PropertyGroup>
<HexalithAspireAppHostSdkVersion Condition="'$(UseHexalithProjectReferences)' == 'true'">17.0.0</HexalithAspireAppHostSdkVersion>
<HexalithAspireAppHostSdkVersion Condition="'$(UseHexalithProjectReferences)' != 'true'">1.0.0</HexalithAspireAppHostSdkVersion>
</PropertyGroup></Project>""")
            project = root / "Source.AppHost.csproj"
            project.write_text('<Project Sdk="Aspire.AppHost.Sdk/$(HexalithAspireAppHostSdkVersion)" />')
            selections = project_sdk_selections(project)
            self.assertEqual([{"Id": "Aspire.AppHost.Sdk", "Version": "17.0.0", "CatalogSelected": True}], selections)


if __name__ == "__main__":
    unittest.main()
