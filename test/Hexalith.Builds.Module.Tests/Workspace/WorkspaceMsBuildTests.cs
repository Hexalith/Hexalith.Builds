// <copyright file="WorkspaceMsBuildTests.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.ModuleTool.Tests.Workspace;

using System.Text.Json;
using System.Xml.Linq;

using Hexalith.Builds.Tooling.Runtime;
using Hexalith.Builds.Tooling.Workspace;

using Microsoft.Build.Evaluation;
using Microsoft.Build.Framework;
using Microsoft.Build.Utilities;

using Shouldly;

using Xunit;

using Task = System.Threading.Tasks.Task;

/// <summary>Verifies generated MSBuild imports override probes and reject mixed origins.</summary>
public sealed class WorkspaceMsBuildTests
{
    /// <summary>Verifies an unrelated malformed production project does not hide a valid requested package candidate.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task MalformedUnrelatedCandidateDoesNotBlockRequestedSourceAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string source = Path.Combine(active, "references", "Hexalith.Dep", "src");
            string good = Path.Combine(source, "Good");
            string broken = Path.Combine(source, "Broken");
            _ = Directory.CreateDirectory(good);
            _ = Directory.CreateDirectory(broken);
            string candidate = Path.Combine(good, "Good.csproj");
            await File.WriteAllTextAsync(candidate, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework><PackageId>Hexalith.Dep.Good</PackageId></PropertyGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(broken, "Broken.csproj"), "<Project Sdk=\"Microsoft.NET.Sdk\"><Import Project=\"missing.props\" /></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string consumer = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><PackageReference Include=\"Hexalith.Dep.Good\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", consumer, "-target:HexalithReconcileSourceMapping", "-getItem:ProjectReference,PackageReference").ConfigureAwait(true);

            result.ExitCode.ShouldBe(0, result.Output);
            using JsonDocument output = JsonDocument.Parse(result.Output);
            output.RootElement.GetProperty("Items").GetProperty("ProjectReference")[0].GetProperty("Identity").GetString().ShouldBe(candidate);
            output.RootElement.GetProperty("Items").GetProperty("PackageReference").GetArrayLength().ShouldBe(0);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies skipped candidate errors identify an unresolved requested package.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task MalformedCandidateReportsMissingIdentityAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string broken = Path.Combine(active, "references", "Hexalith.Dep", "src", "Broken");
            _ = Directory.CreateDirectory(broken);
            await File.WriteAllTextAsync(Path.Combine(broken, "Broken.csproj"), "<Project Sdk=\"Microsoft.NET.Sdk\"><Import Project=\"missing.props\" /></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string consumer = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><PackageReference Include=\"Hexalith.Dep.Missing\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", consumer, "-target:HexalithReconcileSourceMapping", "-v:q").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain("Hexalith.Dep.Missing");
            result.Output.ShouldContain("Broken");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies ordinary restore and build select the source project or central package.</summary>
    /// <param name="mode">The selected tool mode.</param>
    /// <param name="expected">The expected dependency origin.</param>
    /// <param name="startsWithProject">Whether the consumer starts with a project reference.</param>
    /// <returns>A task for the assertion.</returns>
    [Theory]
    [InlineData(WorkspaceMode.Source, "source", false)]
    [InlineData(WorkspaceMode.Package, "package", false)]
    [InlineData(WorkspaceMode.Source, "source", true)]
    [InlineData(WorkspaceMode.Package, "package", true)]
    public async Task NormalBuildSelectsMappedOriginAsync(WorkspaceMode mode, string expected, bool startsWithProject)
    {
        string root = NewDirectory();
        try
        {
            string version = "1.0.0-workspace-" + Guid.NewGuid().ToString("N");
            string feed = Path.Combine(root, "feed");
            string packaged = Path.Combine(root, "packaged");
            _ = Directory.CreateDirectory(feed);
            _ = Directory.CreateDirectory(packaged);
            string packageProject = WriteProject(packaged, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework><PackageId>Hexalith.Dep.Contracts</PackageId><Version>" + version + "</Version></PropertyGroup></Project>");
            await File.WriteAllTextAsync(Path.Combine(packaged, "Origin.cs"), "namespace Hexalith.Dep.Contracts; public static class Origin { public const string Value = \"package\"; }", TestContext.Current.CancellationToken).ConfigureAwait(true);
            CompositionProcessResult pack = await RunPlainDotnetAsync(root, "pack", packageProject, "-o", feed, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);
            pack.ExitCode.ShouldBe(0, pack.Output);

            string active = Path.Combine(root, "active");
            string source = Path.Combine(active, "references", "Hexalith.Dep", "src", "Odd");
            _ = Directory.CreateDirectory(source);
            await File.WriteAllTextAsync(Path.Combine(root, "NuGet.Config"), "<configuration><packageSources><clear /><add key=\"local\" value=\"" + feed + "\" /></packageSources></configuration>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(active, "Directory.Packages.props"), "<Project><PropertyGroup><ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally></PropertyGroup><ItemGroup><PackageVersion Include=\"Hexalith.Dep.Contracts\" Version=\"" + version + "\" /></ItemGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(source, "Identity.props"), "<Project><PropertyGroup><PackageId Condition=\"'$(Configuration)' == 'Debug' or '$(Configuration)' == 'Release'\">Hexalith.Dep.Contracts</PackageId></PropertyGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(source, "Odd.csproj"), "<Project Sdk=\"Microsoft.NET.Sdk\"><Import Project=\"Identity.props\" /><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(source, "Origin.cs"), "namespace Hexalith.Dep.Contracts; public static class Origin { public const string Value = \"source\"; }", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string archived = Path.Combine(active, "references", "Hexalith.Dep", "_bmad-output", "evidence");
            _ = Directory.CreateDirectory(archived);
            await File.WriteAllTextAsync(Path.Combine(archived, "Probe.csproj"), "<Project Sdk=\"Microsoft.NET.Sdk\" />", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string consumerDirectory = Path.Combine(active, "src", "Consumer");
            _ = Directory.CreateDirectory(consumerDirectory);
            string dependencyItem = startsWithProject
                ? "<ProjectReference Include=\"../../references/Hexalith.Dep/src/Odd/Odd.csproj\" />"
                : "<PackageReference Include=\"Hexalith.Dep.Contracts\" />";
            string consumer = WriteProject(consumerDirectory, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework><OutputType>Exe</OutputType></PropertyGroup><ItemGroup>" + dependencyItem + "</ItemGroup></Project>");
            await File.WriteAllTextAsync(Path.Combine(consumerDirectory, "Program.cs"), "System.Console.Write(Hexalith.Dep.Contracts.Origin.Value);", TestContext.Current.CancellationToken).ConfigureAwait(true);
            SourceMapping mapping = Mapping(active, mode);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult run = await RunDotnetAsync(active, mapping, workspace, "build", consumer, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);

            run.ExitCode.ShouldBe(0, run.Output);
            using JsonDocument assets = JsonDocument.Parse(await File.ReadAllTextAsync(Path.Combine(consumerDirectory, "obj", "project.assets.json"), TestContext.Current.CancellationToken).ConfigureAwait(true));
            assets.RootElement.GetProperty("libraries").EnumerateObject().Single(item => item.Name.StartsWith("Hexalith.Dep.Contracts/", StringComparison.Ordinal))
                .Value.GetProperty("type").GetString().ShouldBe(expected == "source" ? "project" : "package");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies a mapped child project converts its dependency on another mapped identity to source.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task MappedChildBuildSelectsSecondSourceIdentityAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string first = Path.Combine(active, "references", "Hexalith.First", "src", "Hexalith.First.Core");
            string second = Path.Combine(active, "references", "Hexalith.Second", "src", "Hexalith.Second.Core");
            _ = Directory.CreateDirectory(first);
            _ = Directory.CreateDirectory(second);
            await File.WriteAllTextAsync(Path.Combine(root, "NuGet.Config"), "<configuration><packageSources><clear /></packageSources></configuration>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string version = "1.0.0-mapping-" + Guid.NewGuid().ToString("N");
            await File.WriteAllTextAsync(Path.Combine(active, "Directory.Packages.props"), "<Project><PropertyGroup><ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally></PropertyGroup><ItemGroup><PackageVersion Include=\"Hexalith.First.Core\" Version=\"" + version + "\" /><PackageVersion Include=\"Hexalith.Second.Core\" Version=\"" + version + "\" /></ItemGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(second, "Hexalith.Second.Core.csproj"), "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework><PackageId>Hexalith.Second.Core</PackageId></PropertyGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(second, "Origin.cs"), "namespace Hexalith.Second; public static class Origin { public const string Value = \"second-source\"; }", TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(first, "Hexalith.First.Core.csproj"), "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework><PackageId>Hexalith.First.Core</PackageId></PropertyGroup><ItemGroup><PackageReference Include=\"Hexalith.Second.Core\" /></ItemGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(first, "Origin.cs"), "namespace Hexalith.First; public static class Origin { public static string Read() => Hexalith.Second.Origin.Value; }", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string consumer = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework><OutputType>Exe</OutputType></PropertyGroup><ItemGroup><PackageReference Include=\"Hexalith.First.Core\" /></ItemGroup></Project>");
            await File.WriteAllTextAsync(Path.Combine(active, "Program.cs"), "System.Console.Write(Hexalith.First.Origin.Read());", TestContext.Current.CancellationToken).ConfigureAwait(true);
            SourceMapping mapping = new(
                WorkspaceMode.Source,
                active,
                "Hexalith.Active",
                [
                    new SourceMappingEntry("Hexalith.Active", "source", active),
                    new SourceMappingEntry("Hexalith.First", "source", Path.Combine(active, "references", "Hexalith.First")),
                    new SourceMappingEntry("Hexalith.Second", "source", Path.Combine(active, "references", "Hexalith.Second")),
                ],
                true);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            SourceMapping.LoadVerified(Path.Combine(workspace, "source-mapping", "mapping.json"), mapping.ContentHash)
                .ContentHash.ShouldBe(mapping.ContentHash);

            CompositionProcessResult run = await RunDotnetAsync(active, mapping, workspace, "build", consumer, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);

            run.ExitCode.ShouldBe(0, run.Output);
            using JsonDocument assets = JsonDocument.Parse(await File.ReadAllTextAsync(Path.Combine(first, "obj", "project.assets.json"), TestContext.Current.CancellationToken).ConfigureAwait(true));
            assets.RootElement.GetProperty("libraries").EnumerateObject().Single(item => item.Name.StartsWith("Hexalith.Second.Core/", StringComparison.Ordinal))
                .Value.GetProperty("type").GetString().ShouldBe("project");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies an uninitialized package root uses the single matching catalog identity.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task UninitializedPackageRootUsesCatalogIdentityAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            await File.WriteAllTextAsync(Path.Combine(active, "Directory.Packages.props"), "<Project><PropertyGroup><ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally></PropertyGroup><ItemGroup><PackageVersion Include=\"Hexalith.Dep.Special\" Version=\"1.0.0\" /></ItemGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><ProjectReference Include=\"references/Hexalith.Dep/src/Odd.csproj\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Package);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithReconcileSourceMapping", "-getItem:ProjectReference,PackageReference").ConfigureAwait(true);

            result.ExitCode.ShouldBe(0, result.Output);
            using JsonDocument output = JsonDocument.Parse(result.Output);
            output.RootElement.GetProperty("Items").GetProperty("ProjectReference").GetArrayLength().ShouldBe(0);
            output.RootElement.GetProperty("Items").GetProperty("PackageReference")[0].GetProperty("Identity").GetString().ShouldBe("Hexalith.Dep.Special");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies separate missing projects cannot collapse to one catalog package.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task MultipleAbsentPackageProjectsAreAmbiguousAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            await File.WriteAllTextAsync(Path.Combine(active, "Directory.Packages.props"), "<Project><PropertyGroup><ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally></PropertyGroup><ItemGroup><PackageVersion Include=\"Hexalith.Dep.Special\" Version=\"1.0.0\" /></ItemGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><ProjectReference Include=\"references/Hexalith.Dep/src/One.csproj\" /><ProjectReference Include=\"references/Hexalith.Dep/src/Two.csproj\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Package);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithReconcileSourceMapping", "-v:q").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain("multiple absent project paths");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies distinct absent paths with exact catalog IDs convert independently.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task MultipleAbsentExactCatalogProjectsConvertToPackagesAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            await File.WriteAllTextAsync(Path.Combine(active, "Directory.Packages.props"), "<Project><PropertyGroup><ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally></PropertyGroup><ItemGroup><PackageVersion Include=\"Hexalith.Dep.Contracts\" Version=\"1.0.0\" /><PackageVersion Include=\"Hexalith.Dep.Client\" Version=\"1.0.0\" /></ItemGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><ProjectReference Include=\"references/Hexalith.Dep/src/Hexalith.Dep.Contracts.csproj\" /><ProjectReference Include=\"references/Hexalith.Dep/src/Hexalith.Dep.Client.csproj\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Package);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithReconcileSourceMapping", "-getItem:ProjectReference,PackageReference").ConfigureAwait(true);

            result.ExitCode.ShouldBe(0, result.Output);
            using JsonDocument output = JsonDocument.Parse(result.Output);
            output.RootElement.GetProperty("Items").GetProperty("ProjectReference").GetArrayLength().ShouldBe(0);
            string[] packageIds = [.. output.RootElement.GetProperty("Items").GetProperty("PackageReference").EnumerateArray().Select(item => item.GetProperty("Identity").GetString()!)];
            packageIds.Length.ShouldBe(2);
            packageIds.ShouldContain("Hexalith.Dep.Contracts");
            packageIds.ShouldContain("Hexalith.Dep.Client");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies build tasks reject mapping bytes changed after the command selected its hash.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task ChangedMappingFileFailsBeforeItemSelectionAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);
            string mappingFile = Path.Combine(workspace, "source-mapping", "mapping.json");
            string contents = await File.ReadAllTextAsync(mappingFile, TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(mappingFile, contents.Replace("Hexalith.Dep", "Hexalith.Other", StringComparison.Ordinal), TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithReconcileSourceMapping", "-v:q").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain("command-resolved hash");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies the real root-declared EventStore tree selects its production package project.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task RootDeclaredEventStoreCandidatesExcludeArchivedEvidenceAsync()
    {
        string platform = Path.GetFullPath(Path.Combine(CompositionTestFiles.RepositoryRoot(), "..", ".."));
        string eventStore = Path.Combine(platform, "references", "Hexalith.EventStore");
        string declarations = Path.Combine(platform, ".gitmodules");
        if (!File.Exists(declarations) || !Directory.Exists(eventStore))
        {
            Assert.Skip("This repository is not inside the Platform root with its EventStore checkout.");
        }

        (await File.ReadAllTextAsync(declarations, TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldContain("path = references/Hexalith.EventStore");
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><PackageReference Include=\"Hexalith.EventStore.Contracts\" /></ItemGroup></Project>");
            SourceMapping mapping = new(WorkspaceMode.Source, active, "Hexalith.Active", [new SourceMappingEntry("Hexalith.Active", "source", active), new SourceMappingEntry("Hexalith.EventStore", "source", eventStore)], true);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithReconcileSourceMapping", "-getItem:ProjectReference,PackageReference").ConfigureAwait(true);

            result.ExitCode.ShouldBe(0, result.Output);
            using JsonDocument output = JsonDocument.Parse(result.Output);
            output.RootElement.GetProperty("Items").GetProperty("PackageReference").GetArrayLength().ShouldBe(0);
            string selected = output.RootElement.GetProperty("Items").GetProperty("ProjectReference")[0].GetProperty("FullPath").GetString()!;
            selected.ShouldBe(Path.Combine(eventStore, "src", "Hexalith.EventStore.Contracts", "Hexalith.EventStore.Contracts.csproj"));
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies the root-declared Commons library layout selects its real source package project.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task RootDeclaredCommonsLibraryCandidateSelectsSourceAsync()
    {
        string platform = Path.GetFullPath(Path.Combine(CompositionTestFiles.RepositoryRoot(), "..", ".."));
        string commons = Path.Combine(platform, "references", "Hexalith.Commons");
        string declarations = Path.Combine(platform, ".gitmodules");
        if (!File.Exists(declarations) || !Directory.Exists(commons))
        {
            Assert.Skip("This repository is not inside the Platform root with its Commons checkout.");
        }

        (await File.ReadAllTextAsync(declarations, TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldContain("path = references/Hexalith.Commons");
        string expected = Path.Combine(commons, "src", "libraries", "Hexalith.Commons.Http", "Hexalith.Commons.Http.csproj");
        File.Exists(expected).ShouldBeTrue();
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><PackageReference Include=\"Hexalith.Commons.Http\" /></ItemGroup></Project>");
            SourceMapping mapping = new(WorkspaceMode.Source, active, "Hexalith.Active", [new SourceMappingEntry("Hexalith.Active", "source", active), new SourceMappingEntry("Hexalith.Commons", "source", commons)], true);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithReconcileSourceMapping", "-getItem:ProjectReference,PackageReference").ConfigureAwait(true);

            result.ExitCode.ShouldBe(0, result.Output);
            using JsonDocument output = JsonDocument.Parse(result.Output);
            output.RootElement.GetProperty("Items").GetProperty("PackageReference").GetArrayLength().ShouldBe(0);
            output.RootElement.GetProperty("Items").GetProperty("ProjectReference")[0].GetProperty("FullPath").GetString().ShouldBe(expected);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies unsupported item metadata is diagnosed before it can change dependency behavior.</summary>
    /// <param name="metadata">The metadata field.</param>
    /// <param name="sourceMode">Whether a package item becomes a project item.</param>
    /// <returns>A task for the assertion.</returns>
    [Theory]
    [InlineData("SetConfiguration", false)]
    [InlineData("SetPlatform", false)]
    [InlineData("Version", false)]
    [InlineData("VersionOverride", false)]
    [InlineData("IncludeAssets", false)]
    [InlineData("ExcludeAssets", false)]
    [InlineData("GeneratePathProperty", false)]
    [InlineData("TreatAsUsed", false)]
    [InlineData("PrunePackageReference", false)]
    [InlineData("SetConfiguration", true)]
    [InlineData("SetPlatform", true)]
    [InlineData("ExcludeAssets", true)]
    [InlineData("IncludeAssets", true)]
    [InlineData("ReferenceOutputAssembly", true)]
    [InlineData("Private", true)]
    public async Task UnsupportedConversionMetadataHasDiagnosticAsync(string metadata, bool sourceMode)
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string source = Path.Combine(active, "references", "Hexalith.Dep", "src", "Hexalith.Dep.Contracts");
            _ = Directory.CreateDirectory(source);
            string dependency = Path.Combine(source, "Hexalith.Dep.Contracts.csproj");
            await File.WriteAllTextAsync(dependency, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string item = sourceMode
                ? "<PackageReference Include=\"Hexalith.Dep.Contracts\" " + metadata + "=\"none\" />"
                : "<ProjectReference Include=\"references/Hexalith.Dep/src/Hexalith.Dep.Contracts/Hexalith.Dep.Contracts.csproj\" " + metadata + "=\"none\" />";
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup>" + item + "</ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, sourceMode ? WorkspaceMode.Source : WorkspaceMode.Package);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithReconcileSourceMapping", "-v:q").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain(metadata);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies only the Web SDK's harmless publish-profile removal is permitted.</summary>
    /// <param name="removedProperty">The property named by ProjectReference metadata.</param>
    /// <param name="accepted">Whether the property is harmless.</param>
    /// <returns>A task for the assertion.</returns>
    [Theory]
    [InlineData("WebPublishProfileFile", true)]
    [InlineData("Configuration", false)]
    [InlineData("WebPublishProfileFile;Configuration", false)]
    public async Task RetainedProjectPropertyRemovalPreservesMappedConfigurationAsync(string removedProperty, bool accepted)
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            await File.WriteAllTextAsync(Path.Combine(active, "Dep.csproj"), "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><ProjectReference Include=\"Dep.csproj\" GlobalPropertiesToRemove=\";" + removedProperty + "\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithReconcileSourceMapping", "-v:q").ConfigureAwait(true);

            if (accepted)
            {
                result.ExitCode.ShouldBe(0, result.Output);
            }
            else
            {
                result.ExitCode.ShouldNotBe(0);
                result.Output.ShouldContain("HXW006");
                result.Output.ShouldContain("GlobalPropertiesToRemove");
            }
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies source Version metadata must equal the central catalog and contain no other override.</summary>
    /// <param name="additionalProperties">The consumer project metadata.</param>
    /// <param name="accepted">Whether it exactly matches the catalog.</param>
    /// <returns>A task for the assertion.</returns>
    [Theory]
    [InlineData("Version=1.0.0", true)]
    [InlineData("Version=1.0.0;", true)]
    [InlineData("; ;Version=1.0.0;;", true)]
    [InlineData("Version=2.0.0", false)]
    [InlineData("Version=1.0.0;Configuration=Release", false)]
    public async Task RetainedProjectVersionMetadataMatchesCatalogAsync(string additionalProperties, bool accepted)
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            await File.WriteAllTextAsync(Path.Combine(active, "Dep.csproj"), "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><PackageVersion Include=\"Dep\" Version=\"1.0.0\" /><ProjectReference Include=\"Dep.csproj\" AdditionalProperties=\"" + additionalProperties + "\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithReconcileSourceMapping", "-v:q").ConfigureAwait(true);

            if (accepted)
            {
                result.ExitCode.ShouldBe(0, result.Output);
            }
            else
            {
                result.ExitCode.ShouldNotBe(0);
                result.Output.ShouldContain("HXW006");
                result.Output.ShouldContain("AdditionalProperties");
            }
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies an owner guard checks each mapped submodule against its own root and required file.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task OwnerSubmoduleGuardChecksEachMappedRootWithoutNestedCheckoutsAsync()
    {
        string root = Directory.CreateTempSubdirectory("hexalith-msbuild-mapped-owner-").FullName;
        try
        {
            string active = Path.Combine(root, "active");
            string commons = Path.Combine(root, "commons");
            string platform = Path.Combine(root, "platform");
            _ = Directory.CreateDirectory(active);
            _ = Directory.CreateDirectory(Path.Combine(commons, ".git"));
            _ = Directory.CreateDirectory(Path.Combine(platform, ".git"));
            string commonsFile = Path.Combine(commons, "src", "Commons.csproj");
            _ = Directory.CreateDirectory(Path.GetDirectoryName(commonsFile)!);
            await File.WriteAllTextAsync(commonsFile, "<Project />", TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(platform, "Platform.slnx"), "<Solution />", TestContext.Current.CancellationToken).ConfigureAwait(true);
            const string content = """
                <Project Sdk="Microsoft.NET.Sdk">
                  <PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup>
                  <ItemGroup>
                    <RequiredRootSubmodule Include="references/Hexalith.Commons">
                      <RequiredFile>src/Commons.csproj</RequiredFile>
                    </RequiredRootSubmodule>
                    <RequiredRootSubmodule Include="references/Hexalith.Platform">
                      <RequiredFile>Platform.slnx</RequiredFile>
                    </RequiredRootSubmodule>
                  </ItemGroup>
                  <Target Name="CheckSubmodules">
                    <Error Condition="!Exists('%(RequiredRootSubmodule.ResolvedRoot)/.git')"
                           Text="Missing mapped checkout: %(RequiredRootSubmodule.Identity)" />
                    <Error Condition="!$([System.IO.File]::Exists('%(RequiredRootSubmodule.ResolvedRoot)/%(RequiredRootSubmodule.RequiredFile)'))"
                           Text="Missing mapped file: %(RequiredRootSubmodule.Identity) at %(RequiredRootSubmodule.ResolvedRoot)" />
                  </Target>
                </Project>
                """;
            string project = WriteProject(active, content);
            SourceMapping mapping = new(
                WorkspaceMode.Source,
                active,
                "Hexalith.Active",
                [
                    new SourceMappingEntry("Hexalith.Active", "source", active),
                    new SourceMappingEntry("Hexalith.Commons", "source", commons),
                ],
                true)
            {
                PlatformIdentity = new PlatformIdentity("commit", "commit", "commit", platform, null, null, null, "identity", true),
            };
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:CheckSubmodules", "-v:q").ConfigureAwait(true);

            result.ExitCode.ShouldBe(0, result.Output);
            Directory.Exists(Path.Combine(active, "references")).ShouldBeFalse();

            // A file in the other mapped checkout cannot satisfy the missing Commons input.
            File.Delete(commonsFile);
            _ = Directory.CreateDirectory(Path.Combine(platform, "src"));
            await File.WriteAllTextAsync(Path.Combine(platform, "src", "Commons.csproj"), "<Project />", TestContext.Current.CancellationToken).ConfigureAwait(true);
            CompositionProcessResult refused = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:CheckSubmodules", "-v:q").ConfigureAwait(true);

            refused.ExitCode.ShouldNotBe(0);
            refused.Output.ShouldContain("Missing mapped file: references/Hexalith.Commons at " + commons);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies retained project items cannot override the selected build configuration.</summary>
    /// <param name="metadata">The project metadata that would override mapped build settings.</param>
    /// <returns>A task for the assertion.</returns>
    [Theory]
    [InlineData("SetConfiguration")]
    [InlineData("SetPlatform")]
    [InlineData("AdditionalProperties")]
    public async Task RetainedProjectConfigurationMetadataHasDiagnosticAsync(string metadata)
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            string dependency = Path.Combine(active, "Dep.csproj");
            await File.WriteAllTextAsync(dependency, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><ProjectReference Include=\"Dep.csproj\" " + metadata + "=\"Release\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithReconcileSourceMapping", "-v:q").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain(metadata);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies explicit project-reference resolution rejects an unmapped child before evaluating it.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task ExplicitResolveProjectReferencesFailsBeforeChildEvaluationAsync()
    {
        string root = NewDirectory();
        try
        {
            string outside = Path.Combine(root, "outside");
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(outside);
            _ = Directory.CreateDirectory(active);
            string marker = Path.Combine(outside, "evaluated.txt");
            string external = WriteProject(outside, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework><ChildEvaluationMarker>" + marker + "</ChildEvaluationMarker></PropertyGroup><Target Name=\"WriteMarker\" BeforeTargets=\"GetTargetPath\"><WriteLinesToFile File=\"$(ChildEvaluationMarker)\" Lines=\"evaluated\" /></Target></Project>");
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><ProjectReference Include=\"" + external + "\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:ResolveProjectReferences", "-v:q").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            Assert.True(result.Output.Contains("HXW006", StringComparison.Ordinal), result.Output);
            File.Exists(marker).ShouldBeFalse();
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies an explicit package identity selects its source project and keeps dependency metadata.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task DistinctPackageIdSelectsSourceAndKeepsMetadataAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string source = Path.Combine(active, "references", "Hexalith.Dep", "src", "Contracts");
            _ = Directory.CreateDirectory(source);
            string dependency = Path.Combine(source, "Contracts.csproj");
            await File.WriteAllTextAsync(dependency, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><PackageId>Hexalith.Dep.Contracts</PackageId></PropertyGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            foreach (string utility in new[] { "tools", "samples", "evidence" })
            {
                foreach (string relative in new[] { utility, Path.Combine("libraries", utility), Path.Combine("Contracts", utility) })
                {
                    string utilityDirectory = Path.Combine(active, "references", "Hexalith.Dep", "src", relative);
                    _ = Directory.CreateDirectory(utilityDirectory);
                    await File.WriteAllTextAsync(
                        Path.Combine(utilityDirectory, "Probe.csproj"),
                        "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><PackageId>Hexalith.Dep.Contracts</PackageId></PropertyGroup></Project>",
                        TestContext.Current.CancellationToken).ConfigureAwait(true);
                }
            }

            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><PackageReference Include=\"Hexalith.Dep.Contracts\" Aliases=\"global,DepAlias\" PrivateAssets=\"all\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithReconcileSourceMapping", "-getItem:ProjectReference,PackageReference").ConfigureAwait(true);

            result.ExitCode.ShouldBe(0, result.Output);
            using JsonDocument output = JsonDocument.Parse(result.Output);
            JsonElement items = output.RootElement.GetProperty("Items");
            items.GetProperty("PackageReference").GetArrayLength().ShouldBe(0);
            JsonElement selected = items.GetProperty("ProjectReference")[0];
            selected.GetProperty("FullPath").GetString().ShouldBe(dependency);
            selected.GetProperty("Aliases").GetString().ShouldBe("global,DepAlias");
            selected.GetProperty("PrivateAssets").GetString().ShouldBe("all");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies generated project items keep literal wildcard characters in Unix paths.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task SourceProjectPathWithWildcardsIsLiteralAsync()
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("Windows does not allow wildcard characters in directory names.");
        }

        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string source = Path.Combine(active, "references", "Hexalith.Dep", "src", "Contracts*?");
            _ = Directory.CreateDirectory(source);
            string dependency = Path.Combine(source, "Contracts*?.csproj");
            await File.WriteAllTextAsync(dependency, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><PackageId>Hexalith.Dep.Contracts</PackageId></PropertyGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><PackageReference Include=\"Hexalith.Dep.Contracts\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithReconcileSourceMapping", "-getItem:ProjectReference,PackageReference").ConfigureAwait(true);

            result.ExitCode.ShouldBe(0, result.Output);
            using JsonDocument output = JsonDocument.Parse(result.Output);
            JsonElement items = output.RootElement.GetProperty("Items");
            items.GetProperty("PackageReference").GetArrayLength().ShouldBe(0);
            items.GetProperty("ProjectReference").GetArrayLength().ShouldBe(1);
            items.GetProperty("ProjectReference")[0].GetProperty("FullPath").GetString().ShouldBe(dependency);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies package conversion leaves same-named projects in the active module mapped.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task PackageConversionUsesPhysicalOriginAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string packageRoot = Path.Combine(active, "references", "Hexalith.Dep");
            _ = Directory.CreateDirectory(packageRoot);
            string activeDependency = Path.Combine(active, "Hexalith.Dep.Contracts.csproj");
            string packageDependency = Path.Combine(packageRoot, "Hexalith.Dep.Contracts.csproj");
            const string dependencyProject = "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>";
            await File.WriteAllTextAsync(activeDependency, dependencyProject, TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(packageDependency, dependencyProject, TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(active, "Directory.Packages.props"), "<Project><PropertyGroup><ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally></PropertyGroup><ItemGroup><PackageVersion Include=\"Hexalith.Dep.Contracts\" Version=\"1.0.0\" /></ItemGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><ProjectReference Include=\"Hexalith.Dep.Contracts.csproj\" Aliases=\"ActiveAlias\" /><ProjectReference Include=\"references/Hexalith.Dep/Hexalith.Dep.Contracts.csproj\" PrivateAssets=\"all\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Package);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithReconcileSourceMapping", "-getItem:ProjectReference,PackageReference").ConfigureAwait(true);

            result.ExitCode.ShouldBe(0, result.Output);
            using JsonDocument output = JsonDocument.Parse(result.Output);
            JsonElement items = output.RootElement.GetProperty("Items");
            items.GetProperty("ProjectReference").GetArrayLength().ShouldBe(1);
            items.GetProperty("ProjectReference")[0].GetProperty("FullPath").GetString().ShouldBe(activeDependency);
            items.GetProperty("ProjectReference")[0].GetProperty("Aliases").GetString().ShouldBe("ActiveAlias");
            items.GetProperty("PackageReference").GetArrayLength().ShouldBe(1);
            items.GetProperty("PackageReference")[0].GetProperty("Identity").GetString().ShouldBe("Hexalith.Dep.Contracts");
            items.GetProperty("PackageReference")[0].GetProperty("PrivateAssets").GetString().ShouldBe("all");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies package conversion uses the catalog even when a checkout project declares another ID.</summary>
    /// <param name="gitMarkerPresent">Whether the package root has a Git marker.</param>
    /// <returns>A task for the assertion.</returns>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task PackageProjectBytesCannotOverrideCatalogIdentityAsync(bool gitMarkerPresent)
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string packageRoot = Path.Combine(active, "references", "Hexalith.Dep");
            _ = Directory.CreateDirectory(packageRoot);
            if (gitMarkerPresent)
            {
                _ = Directory.CreateDirectory(Path.Combine(packageRoot, ".git"));
            }

            await File.WriteAllTextAsync(
                Path.Combine(packageRoot, "Odd.csproj"),
                "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><PackageId>Hexalith.Dep.Untrusted</PackageId></PropertyGroup></Project>",
                TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(
                Path.Combine(active, "Directory.Packages.props"),
                "<Project><PropertyGroup><ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally></PropertyGroup><ItemGroup><PackageVersion Include=\"Hexalith.Dep.Trusted\" Version=\"1.0.0\" /></ItemGroup></Project>",
                TestContext.Current.CancellationToken).ConfigureAwait(true);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><ProjectReference Include=\"references/Hexalith.Dep/Odd.csproj\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Package);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithReconcileSourceMapping", "-getItem:ProjectReference,PackageReference").ConfigureAwait(true);

            result.ExitCode.ShouldBe(0, result.Output);
            using JsonDocument output = JsonDocument.Parse(result.Output);
            output.RootElement.GetProperty("Items").GetProperty("ProjectReference").GetArrayLength().ShouldBe(0);
            output.RootElement.GetProperty("Items").GetProperty("PackageReference")[0].GetProperty("Identity").GetString().ShouldBe("Hexalith.Dep.Trusted");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies an absent project behind an escaping package-root link cannot become a package item.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task MissingProjectBehindEscapingLinkIsUnmappedAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string packageRoot = Path.Combine(active, "references", "Hexalith.Dep");
            string outside = Path.Combine(root, "outside");
            _ = Directory.CreateDirectory(packageRoot);
            _ = Directory.CreateDirectory(outside);
            _ = Directory.CreateSymbolicLink(Path.Combine(packageRoot, "alias"), outside);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><ProjectReference Include=\"references/Hexalith.Dep/alias/Hexalith.Dep.Contracts.csproj\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Package);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithValidateSourceProjectsBeforeRestore", "-v:q").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain("alias");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies project-only reference settings fail conversion with an actionable rule.</summary>
    /// <param name="metadata">The project-only metadata name.</param>
    /// <param name="value">The metadata value.</param>
    /// <returns>A task for the assertion.</returns>
    [Theory]
    [InlineData("ReferenceOutputAssembly", "false")]
    [InlineData("EmbedInteropTypes", "true")]
    public async Task UnsupportedProjectMetadataStopsPackageConversionAsync(string metadata, string value)
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string packageRoot = Path.Combine(active, "references", "Hexalith.Dep");
            _ = Directory.CreateDirectory(packageRoot);
            await File.WriteAllTextAsync(Path.Combine(packageRoot, "Hexalith.Dep.Contracts.csproj"), "<Project Sdk=\"Microsoft.NET.Sdk\" />", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><ProjectReference Include=\"references/Hexalith.Dep/Hexalith.Dep.Contracts.csproj\" " + metadata + "=\"" + value + "\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Package);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithReconcileSourceMapping", "-v:q").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain(metadata);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies a consumer target cannot retain items selected after resetting a mapping probe.</summary>
    /// <param name="mode">The selected mode.</param>
    /// <returns>A task for the assertion.</returns>
    [Theory]
    [InlineData(WorkspaceMode.Source)]
    [InlineData(WorkspaceMode.Package)]
    public async Task ConsumerTargetItemsFollowToolModeAsync(WorkspaceMode mode)
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string sibling = Path.Combine(root, "sibling");
            string source = Path.Combine(active, "references", "Hexalith.Dep", "src", "Hexalith.Dep.Contracts");
            _ = Directory.CreateDirectory(active);
            _ = Directory.CreateDirectory(sibling);
            _ = Directory.CreateDirectory(source);
            string selectedSource = Path.Combine(source, "Hexalith.Dep.Contracts.csproj");
            await File.WriteAllTextAsync(selectedSource, "<Project Sdk=\"Microsoft.NET.Sdk\" />", TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(sibling, "Hexalith.Dep.Contracts.csproj"), "<Project Sdk=\"Microsoft.NET.Sdk\" />", TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(active, "Directory.Packages.props"), "<Project><PropertyGroup><ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally></PropertyGroup><ItemGroup><PackageVersion Include=\"Hexalith.Dep.Contracts\" Version=\"1.0.0\" /></ItemGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>");
            string reset = mode == WorkspaceMode.Source ? "false" : "true";
            string consumerTargets = "<Project><PropertyGroup><HexalithDepRoot>" + sibling + "</HexalithDepRoot><HexalithDepFromSource>" + reset + "</HexalithDepFromSource></PropertyGroup>"
                + "<Choose><When Condition=\"'$(HexalithDepFromSource)' == 'true'\"><ItemGroup>"
                + "<ProjectReference Include=\"$(HexalithDepRoot)/src/Hexalith.Dep.Contracts/Hexalith.Dep.Contracts.csproj\" />"
                + "</ItemGroup></When><Otherwise><ItemGroup><PackageReference Include=\"Hexalith.Dep.Contracts\" />"
                + "</ItemGroup></Otherwise></Choose></Project>";
            await File.WriteAllTextAsync(
                Path.Combine(active, "Directory.Build.targets"),
                consumerTargets,
                TestContext.Current.CancellationToken).ConfigureAwait(true);
            SourceMapping mapping = Mapping(active, mode);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);
            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithReconcileSourceMapping", "-getItem:ProjectReference,PackageReference", "-getProperty:CustomBeforeDirectoryBuildProps,HexalithSourceMappingApplies").ConfigureAwait(true);

            result.ExitCode.ShouldBe(0, result.Output);
            using JsonDocument output = JsonDocument.Parse(result.Output);
            output.RootElement.GetProperty("Properties").GetProperty("CustomBeforeDirectoryBuildProps").GetString().ShouldBe(SourceMappingMaterializer.TargetsPath(workspace));
            JsonElement items = output.RootElement.GetProperty("Items");
            if (mode == WorkspaceMode.Source)
            {
                items.GetProperty("ProjectReference").GetArrayLength().ShouldBe(1);
                items.GetProperty("ProjectReference")[0].GetProperty("Identity").GetString().ShouldBe(selectedSource);
                items.GetProperty("PackageReference").GetArrayLength().ShouldBe(0);
            }
            else
            {
                items.GetProperty("ProjectReference").GetArrayLength().ShouldBe(0);
                items.GetProperty("PackageReference").GetArrayLength().ShouldBe(1);
                items.GetProperty("PackageReference")[0].GetProperty("Identity").GetString().ShouldBe("Hexalith.Dep.Contracts");
            }
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies source and package mode override optional sibling probes from the same consumer tree.</summary>
    /// <param name="mode">The selected mode.</param>
    /// <param name="siblingPresent">Whether the optional sibling exists.</param>
    /// <param name="sourceExpected">The expected source flag.</param>
    /// <param name="nugetExpected">The expected NuGet flag.</param>
    /// <param name="configuration">The expected configuration.</param>
    /// <returns>A task for the assertions.</returns>
    [Theory]
    [InlineData(WorkspaceMode.Source, true, "true", "false", "Debug")]
    [InlineData(WorkspaceMode.Source, false, "true", "false", "Debug")]
    [InlineData(WorkspaceMode.Package, true, "false", "true", "Release")]
    [InlineData(WorkspaceMode.Package, false, "false", "true", "Release")]
    public async Task ToolModeOverridesConsumerProbesAsync(WorkspaceMode mode, bool siblingPresent, string sourceExpected, string nugetExpected, string configuration)
    {
        string root = NewDirectory();
        try
        {
            string sibling = Path.Combine(root, "Hexalith.Dep");
            if (siblingPresent)
            {
                _ = Directory.CreateDirectory(sibling);
            }

            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>");
            await File.WriteAllTextAsync(
                Path.Combine(active, "Directory.Build.props"),
                "<Project><PropertyGroup><HexalithDepRoot Condition=\"Exists('../Hexalith.Dep')\">" + sibling + "</HexalithDepRoot><HexalithDepFromSource>true</HexalithDepFromSource><UseHexalithProjectReferences>false</UseHexalithProjectReferences><UseNuGetDeps>true</UseNuGetDeps></PropertyGroup></Project>",
                TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(
                Path.Combine(active, "Directory.Build.targets"),
                "<Project><PropertyGroup><HexalithDepRoot>" + sibling + "</HexalithDepRoot><HexalithDepFromSource>false</HexalithDepFromSource><UseHexalithProjectReferences>false</UseHexalithProjectReferences><UseNuGetDeps>true</UseNuGetDeps><Configuration>Other</Configuration></PropertyGroup></Project>",
                TestContext.Current.CancellationToken).ConfigureAwait(true);
            SourceMapping mapping = Mapping(active, mode);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(
                active,
                mapping,
                workspace,
                "msbuild",
                project,
                "-getProperty:HexalithDepRoot,HexalithDepFromSource,UseHexalithProjectReferences,UseNuGetDeps,Configuration,HexalithSourceMappingMode,HexalithSourceMappingHash,_HXWPreLateConfiguration,_HXWPreLateHexalithDepFromSource").ConfigureAwait(true);

            result.ExitCode.ShouldBe(0, result.Output);
            result.Output.ShouldContain("\"UseHexalithProjectReferences\": \"" + sourceExpected + "\"");
            result.Output.ShouldContain("\"UseNuGetDeps\": \"" + nugetExpected + "\"");
            result.Output.ShouldContain("\"Configuration\": \"" + configuration + "\"");
            result.Output.ShouldContain("\"HexalithSourceMappingHash\": \"" + mapping.ContentHash + "\"");
            result.Output.ShouldContain("\"_HXWPreLateConfiguration\": \"Other\"");
            result.Output.ShouldContain("\"_HXWPreLateHexalithDepFromSource\": \"false\"");

            CompositionProcessResult build = await RunDotnetAsync(
                active,
                mapping,
                workspace,
                "build",
                project,
                "-v:q",
                "-p:NuGetAudit=false").ConfigureAwait(true);
            build.ExitCode.ShouldNotBe(0);
            build.Output.ShouldContain("HXW006");

            // SDK 11 forwards Configuration as a global property during build, so the first
            // mutable late override is the source flag or dependency root instead.
            build.Output.ShouldContain(mode == WorkspaceMode.Source
                ? "_HXWPreLateUseHexalithProjectReferences"
                : "_HXWPreLateHexalithDepRoot");
            result.Output.ShouldContain("\"HexalithDepFromSource\": \"" + sourceExpected + "\"");
            using JsonDocument output = JsonDocument.Parse(result.Output);
            output.RootElement.GetProperty("Properties").GetProperty("HexalithDepRoot").GetString().ShouldBe(Path.Combine(active, "references", "Hexalith.Dep"));
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies a late consumer origin flag cannot be hidden by the mapping's final property import.</summary>
    /// <param name="mode">The selected tool mode.</param>
    /// <returns>A task for the assertion.</returns>
    [Theory]
    [InlineData(WorkspaceMode.Source)]
    [InlineData(WorkspaceMode.Package)]
    public async Task DirectoryBuildTargetsCannotHideOriginFlagOverrideAsync(WorkspaceMode mode)
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            string lateTargets = "<Project><PropertyGroup><UseHexalithProjectReferences>"
                + (mode == WorkspaceMode.Source ? "false" : "true")
                + "</UseHexalithProjectReferences></PropertyGroup></Project>";
            await File.WriteAllTextAsync(Path.Combine(active, "Directory.Build.targets"), lateTargets, TestContext.Current.CancellationToken).ConfigureAwait(true);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>");
            SourceMapping mapping = Mapping(active, mode);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "build", project, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain("_HXWPreLateUseHexalithProjectReferences");
            result.Output.ShouldContain(mode == WorkspaceMode.Source ? "expected 'true' but was 'false'" : "expected 'false' but was 'true'");
            File.Exists(Path.Combine(active, "obj", "project.assets.json")).ShouldBeFalse();
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies late root and Tenants path overrides cannot be hidden by the final import.</summary>
    /// <param name="property">The consumer property to redirect.</param>
    /// <returns>A task for the assertion.</returns>
    [Theory]
    [InlineData("HexalithSourceMappingRoot")]
    [InlineData("HexalithDepRoot")]
    [InlineData("HexalithTenantsBasePath")]
    public async Task DirectoryBuildTargetsCannotHideMappedPathOverrideAsync(string property)
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string outside = Path.Combine(root, "outside");
            _ = Directory.CreateDirectory(active);
            _ = Directory.CreateDirectory(outside);
            string lateTargets = "<Project><PropertyGroup><" + property + ">" + outside + "</" + property + "></PropertyGroup></Project>";
            await File.WriteAllTextAsync(Path.Combine(active, "Directory.Build.targets"), lateTargets, TestContext.Current.CancellationToken).ConfigureAwait(true);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>");
            SourceMapping mapping = new(
                WorkspaceMode.Source,
                active,
                "Hexalith.Active",
                [
                    new SourceMappingEntry("Hexalith.Active", "source", active),
                    new SourceMappingEntry("Hexalith.Dep", "source", Path.Combine(active, "references", "Hexalith.Dep")),
                    new SourceMappingEntry("Hexalith.Tenants", "source", Path.Combine(active, "references", "Hexalith.Tenants")),
                ],
                true);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "build", project, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain("_HXWPreLate" + property);
            File.Exists(Path.Combine(active, "obj", "project.assets.json")).ShouldBeFalse();
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies a lookalike final import path is not accepted as the selected import.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task LookalikeFinalImportPathFailsMappingGuardAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);
            string lookalike = SourceMappingMaterializer.FinalTargetsPath(workspace) + ".lookalike.targets";
            File.Copy(SourceMappingMaterializer.FinalTargetsPath(workspace), lookalike);
            Dictionary<string, string> environment = SourceMappingMaterializer.Environment(mapping, workspace)
                .ToDictionary(pair => pair.Key, pair => pair.Value, StringComparer.Ordinal);
            environment["AfterMicrosoftNETSdkTargets"] = lookalike;

            CompositionProcessResult result = await RunProcessAsync(active, environment, "msbuild", project, "-target:HexalithVerifySourceMappingSelection", "-v:q").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0, result.Output);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain("AfterMicrosoftNETSdkTargets");
            result.Output.ShouldContain("import '" + SourceMappingMaterializer.FinalTargetsPath(workspace) + "'");
            result.Output.ShouldContain("but was '" + lookalike + "'");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies restoring the final import-list property cannot hide an explicitly suppressed SDK import.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task SuppressedFinalSdkImportFailsMappingGuardAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);
            string content = "<Project><Import Project=\"Sdk.props\" Sdk=\"Microsoft.NET.Sdk\" />"
                + "<PropertyGroup><TargetFramework>net11.0</TargetFramework><AfterMicrosoftNETSdkTargets></AfterMicrosoftNETSdkTargets></PropertyGroup>"
                + "<Import Project=\"Sdk.targets\" Sdk=\"Microsoft.NET.Sdk\" />"
                + "<PropertyGroup><AfterMicrosoftNETSdkTargets>" + SourceMappingMaterializer.FinalTargetsPath(workspace) + "</AfterMicrosoftNETSdkTargets></PropertyGroup></Project>";
            string project = WriteProject(active, content);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithVerifySourceMappingSelection", "-v:q").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0, result.Output);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain("final SDK source mapping targets import was cleared or never evaluated");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies malformed NuGet library shapes return a mapping diagnostic.</summary>
    /// <param name="assets">The malformed assets JSON.</param>
    /// <returns>A task for the assertion.</returns>
    [Theory]
    [InlineData("{\"libraries\":[]}")]
    [InlineData("{\"libraries\":{\"Hexalith.Dep.Contracts/1.0.0\":{\"type\":5}}}")]
    [InlineData("{\"libraries\":{\"Hexalith.Dep.Contracts/1.0.0\":[]}}")]
    public async Task MalformedAssetsLibrariesReportHxw005Async(string assets)
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);
            string assetsFile = Path.Combine(root, "malformed.assets.json");
            await File.WriteAllTextAsync(assetsFile, assets, TestContext.Current.CancellationToken).ConfigureAwait(true);
            string project = Path.Combine(active, "Validate.proj");
            string taskAssembly = typeof(SourceMappingMaterializer).Assembly.Location;
            string mappingFile = Path.Combine(workspace, "source-mapping", "mapping.json");
            string content = "<Project><UsingTask TaskName=\"Hexalith.Builds.Tooling.Workspace.SourceMappingValidationTask\" AssemblyFile=\"" + taskAssembly + "\" />"
                + "<Target Name=\"Validate\"><SourceMappingValidationTask MappingFile=\"" + mappingFile + "\" MappingHash=\"" + mapping.ContentHash
                + "\" AssetsFile=\"" + assetsFile + "\" /></Target></Project>";
            await File.WriteAllTextAsync(project, content, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunPlainDotnetAsync(active, "msbuild", project, "-target:Validate", "-v:q").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW005");
            result.Output.ShouldContain(assetsFile);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies an external ProjectReference fails instead of resolving a sibling source.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task UnmappedProjectReferenceStopsBuildAsync()
    {
        string root = NewDirectory();
        try
        {
            string outside = Path.Combine(root, "outside");
            _ = Directory.CreateDirectory(outside);
            string outsideProject = WriteProject(outside, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>");
            string namedOutside = Path.Combine(outside, "Outside.csproj");
            File.Move(outsideProject, namedOutside);
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><ProjectReference Include=\"../outside/Outside.csproj\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "build", project, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain(namedOutside);
            File.Exists(Path.Combine(active, "obj", "project.assets.json")).ShouldBeFalse("Unmapped projects must fail before implicit restore writes assets.");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies a consumer cannot remove validation or change mapping selection by overriding late hooks.</summary>
    /// <param name="alterMode">Whether the consumer also overrides the selected mode.</param>
    /// <returns>A task for the assertion.</returns>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ConsumerLateImportOverridesStillValidateMappingAsync(bool alterMode)
    {
        string root = NewDirectory();
        try
        {
            string outside = Path.Combine(root, "outside");
            _ = Directory.CreateDirectory(outside);
            string outsideProject = Path.Combine(outside, "Outside.csproj");
            await File.WriteAllTextAsync(outsideProject, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            string content = "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework>"
                + "<AfterMicrosoftNETSdkTargets></AfterMicrosoftNETSdkTargets>"
                + "<CustomAfterDirectoryBuildTargets></CustomAfterDirectoryBuildTargets>"
                + (alterMode ? "<HexalithSourceMappingMode>package</HexalithSourceMappingMode>" : string.Empty)
                + "</PropertyGroup>"
                + "<ItemGroup><ProjectReference Include=\"../outside/Outside.csproj\" /></ItemGroup></Project>";
            string project = WriteProject(active, content);
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "build", project, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain(alterMode ? "Source mapping property 'HexalithSourceMappingMode'" : "Source mapping property");
            File.Exists(Path.Combine(active, "obj", "project.assets.json")).ShouldBeFalse();
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies generated host shims do not receive consumer overrides in either mode.</summary>
    /// <param name="mode">The selected tool mode.</param>
    /// <returns>A task for the assertion.</returns>
    [Theory]
    [InlineData(WorkspaceMode.Source)]
    [InlineData(WorkspaceMode.Package)]
    public async Task PackagedHostProjectStaysOutsideMappingScopeAsync(WorkspaceMode mode)
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            SourceMapping mapping = Mapping(active, mode);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);
            string host = Path.Combine(workspace, "hosts", "eventstore");
            _ = Directory.CreateDirectory(host);
            string project = WriteProject(host, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><PackageReference Include=\"Hexalith.Dep.Unmapped\" /></ItemGroup></Project>");

            CompositionProcessResult result = await RunDotnetAsync(host, mapping, workspace, "msbuild", project, "-target:HexalithReconcileSourceMapping", "-getProperty:HexalithSourceMappingApplies,UseHexalithProjectReferences,HexalithSourceMappingHash", "-getItem:ProjectReference,PackageReference").ConfigureAwait(true);

            result.ExitCode.ShouldBe(0, result.Output);
            result.Output.ShouldContain("\"HexalithSourceMappingApplies\": \"\"");
            result.Output.ShouldContain("\"UseHexalithProjectReferences\": \"\"");
            result.Output.ShouldContain("\"HexalithSourceMappingHash\": \"\"");
            using JsonDocument output = JsonDocument.Parse(result.Output);
            output.RootElement.GetProperty("Items").GetProperty("ProjectReference").GetArrayLength().ShouldBe(0);
            output.RootElement.GetProperty("Items").GetProperty("PackageReference")[0].GetProperty("Identity").GetString().ShouldBe("Hexalith.Dep.Unmapped");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies an undeclared checkout under <c>references/</c> cannot hide beneath the active root.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task UnmappedNestedReferenceStopsBuildAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            string nested = Path.Combine(active, "references", "Hexalith.Unmapped");
            _ = Directory.CreateDirectory(nested);
            string nestedProject = Path.Combine(nested, "Unmapped.csproj");
            await File.WriteAllTextAsync(nestedProject, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><ProjectReference Include=\"references/Hexalith.Unmapped/Unmapped.csproj\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "build", project, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain(nestedProject);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies a source identity cannot also arrive as a restored package.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task PackageCopyOfSourceIdentityStopsBuildAsync()
    {
        string root = NewDirectory();
        try
        {
            string feed = Path.Combine(root, "feed");
            _ = Directory.CreateDirectory(feed);
            string packageDirectory = Path.Combine(root, "package");
            _ = Directory.CreateDirectory(packageDirectory);
            string packageProject = WriteProject(
                packageDirectory,
                "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework><PackageId>Hexalith.Dep.Contracts</PackageId><Version>1.0.0</Version></PropertyGroup></Project>");
            await File.WriteAllTextAsync(Path.Combine(packageDirectory, "Class1.cs"), "public class Class1 {}", TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(root, "NuGet.Config"), "<configuration><packageSources><clear /><add key=\"local\" value=\"" + feed + "\" /></packageSources></configuration>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            CompositionProcessResult pack = await RunPlainDotnetAsync(root, "pack", packageProject, "-o", feed, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);
            pack.ExitCode.ShouldBe(0, pack.Output);

            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            await File.WriteAllTextAsync(
                Path.Combine(active, "Directory.Packages.props"),
                "<Project><PropertyGroup><ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally></PropertyGroup><ItemGroup><PackageVersion Include=\"Hexalith.Dep.Contracts\" Version=\"1.0.0\" /></ItemGroup></Project>",
                TestContext.Current.CancellationToken).ConfigureAwait(true);
            string mappedSource = Path.Combine(active, "references", "Hexalith.Dep", "src", "Hexalith.Dep.Contracts");
            _ = Directory.CreateDirectory(mappedSource);
            await File.WriteAllTextAsync(Path.Combine(mappedSource, "Hexalith.Dep.Contracts.csproj"), "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string project = WriteProject(
                active,
                "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><ProjectReference Include=\"references/Hexalith.Dep/src/Hexalith.Dep.Contracts/Hexalith.Dep.Contracts.csproj\" /><PackageReference Include=\"Hexalith.Dep.Contracts\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "build", project, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0, result.Output);
            result.Output.ShouldContain("HXW005");
            result.Output.ShouldContain("Hexalith.Dep.Contracts/1.0.0");

            string wrapperDirectory = Path.Combine(root, "wrapper");
            _ = Directory.CreateDirectory(wrapperDirectory);
            string wrapperProject = WriteProject(
                wrapperDirectory,
                "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework><PackageId>Hexalith.Wrapper</PackageId><Version>1.0.0</Version></PropertyGroup><ItemGroup><PackageReference Include=\"Hexalith.Dep.Contracts\" Version=\"1.0.0\" /></ItemGroup></Project>");
            await File.WriteAllTextAsync(Path.Combine(wrapperDirectory, "Class1.cs"), "public class Wrapper {}", TestContext.Current.CancellationToken).ConfigureAwait(true);
            CompositionProcessResult wrapperPack = await RunPlainDotnetAsync(root, "pack", wrapperProject, "-o", feed, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);
            wrapperPack.ExitCode.ShouldBe(0, wrapperPack.Output);
            await File.WriteAllTextAsync(
                Path.Combine(active, "Directory.Packages.props"),
                "<Project><PropertyGroup><ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally></PropertyGroup><ItemGroup><PackageVersion Include=\"Hexalith.Wrapper\" Version=\"1.0.0\" /></ItemGroup></Project>",
                TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(
                project,
                "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><PackageReference Include=\"Hexalith.Wrapper\" /></ItemGroup></Project>",
                TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult transitive = await RunDotnetAsync(active, mapping, workspace, "build", project, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);

            transitive.ExitCode.ShouldNotBe(0, transitive.Output);
            transitive.Output.ShouldContain("HXW005");
            transitive.Output.ShouldContain("Hexalith.Dep.Contracts/1.0.0");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies duplicate packages without compile assets still report the restored version.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task AssetlessPackageCopyReportsRestoredVersionAsync()
    {
        string root = NewDirectory();
        try
        {
            string feed = Path.Combine(root, "feed");
            _ = Directory.CreateDirectory(feed);
            await File.WriteAllTextAsync(Path.Combine(root, "NuGet.Config"), "<configuration><packageSources><clear /><add key=\"local\" value=\"" + feed + "\" /></packageSources></configuration>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string packageDirectory = Path.Combine(root, "package");
            _ = Directory.CreateDirectory(packageDirectory);
            string packageProject = WriteProject(packageDirectory, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework><PackageId>Hexalith.Dep.Meta</PackageId><Version>2.0.0</Version><IncludeBuildOutput>false</IncludeBuildOutput><NoPackageAnalysis>true</NoPackageAnalysis></PropertyGroup><ItemGroup><None Include=\"data.txt\" Pack=\"true\" PackagePath=\"contentFiles/any/any/\" /></ItemGroup></Project>");
            await File.WriteAllTextAsync(Path.Combine(packageDirectory, "data.txt"), "assetless", TestContext.Current.CancellationToken).ConfigureAwait(true);
            CompositionProcessResult pack = await RunPlainDotnetAsync(root, "pack", packageProject, "-o", feed, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);
            pack.ExitCode.ShouldBe(0, pack.Output);

            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            await File.WriteAllTextAsync(Path.Combine(active, "Directory.Packages.props"), "<Project><PropertyGroup><ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally></PropertyGroup><ItemGroup><PackageVersion Include=\"Hexalith.Dep.Meta\" Version=\"2.0.0\" /></ItemGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><PackageReference Include=\"Hexalith.Dep.Meta\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "build", project, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0, result.Output);
            result.Output.ShouldContain("HXW005");
            result.Output.ShouldContain("Hexalith.Dep.Meta/2.0.0");
            File.Exists(Path.Combine(active, "obj", "project.assets.json")).ShouldBeFalse();
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies Commons variants and the EventStore Tenants base path follow the selected identity.</summary>
    /// <param name="mode">The selected mode.</param>
    /// <param name="expected">The expected source flag.</param>
    /// <returns>A task for the assertion.</returns>
    [Theory]
    [InlineData(WorkspaceMode.Source, "true")]
    [InlineData(WorkspaceMode.Package, "false")]
    public async Task ConsumerSpecificPropertiesFollowMappedIdentityAsync(WorkspaceMode mode, string expected)
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>");
            await File.WriteAllTextAsync(
                Path.Combine(active, "Directory.Build.props"),
                "<Project><PropertyGroup><HexalithCommonsRoot>../sibling</HexalithCommonsRoot><HexalithCommonsHttpFromSource>true</HexalithCommonsHttpFromSource><HexalithCommonsServiceDefaultsFromSource>true</HexalithCommonsServiceDefaultsFromSource><HexalithTenantsBasePath>../sibling/src</HexalithTenantsBasePath></PropertyGroup></Project>",
                TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(
                Path.Combine(active, "Directory.Build.targets"),
                "<Project><PropertyGroup><HexalithCommonsHttpFromSource>true</HexalithCommonsHttpFromSource><HexalithCommonsServiceDefaultsFromSource>true</HexalithCommonsServiceDefaultsFromSource><HexalithTenantsBasePath>../sibling/src</HexalithTenantsBasePath></PropertyGroup></Project>",
                TestContext.Current.CancellationToken).ConfigureAwait(true);
            string commons = Path.Combine(active, "references", "Hexalith.Commons");
            string tenants = Path.Combine(active, "references", "Hexalith.Tenants");
            SourceMapping mapping = new(
                mode,
                active,
                "Hexalith.Active",
                [
                    new SourceMappingEntry("Hexalith.Active", "source", active),
                    new SourceMappingEntry("Hexalith.Commons", mode == WorkspaceMode.Source ? "source" : "package", mode == WorkspaceMode.Source ? commons : null),
                    new SourceMappingEntry("Hexalith.Tenants", mode == WorkspaceMode.Source ? "source" : "package", mode == WorkspaceMode.Source ? tenants : null),
                ],
                true);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(
                active,
                mapping,
                workspace,
                "msbuild",
                project,
                "-getProperty:HexalithCommonsHttpFromSource,HexalithCommonsServiceDefaultsFromSource,HexalithTenantsBasePath").ConfigureAwait(true);

            result.ExitCode.ShouldBe(0, result.Output);
            result.Output.ShouldContain("\"HexalithCommonsHttpFromSource\": \"" + expected + "\"");
            result.Output.ShouldContain("\"HexalithCommonsServiceDefaultsFromSource\": \"" + expected + "\"");
            using JsonDocument output = JsonDocument.Parse(result.Output);
            output.RootElement.GetProperty("Properties").GetProperty("HexalithTenantsBasePath").GetString().ShouldBe(mode == WorkspaceMode.Source ? Path.Combine(tenants, "src") : string.Empty);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies a symlink under the mapped root cannot import external source.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task SymlinkedProjectReferenceOutsideMappedRootStopsBuildAsync()
    {
        string root = NewDirectory();
        try
        {
            string outside = Path.Combine(root, "outside");
            _ = Directory.CreateDirectory(outside);
            string outsideProject = WriteProject(outside, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>");
            File.Move(outsideProject, Path.Combine(outside, "External.csproj"));
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            _ = Directory.CreateSymbolicLink(Path.Combine(active, "linked"), outside);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><ProjectReference Include=\"linked/External.csproj\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "build", project, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain("linked");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies an alias inside the active root cannot expose a package-only reference as source.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task AliasToPackageOnlyReferenceStopsBuildAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string dependency = Path.Combine(active, "references", "Hexalith.Dep");
            _ = Directory.CreateDirectory(dependency);
            await File.WriteAllTextAsync(Path.Combine(dependency, "Dep.csproj"), "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            _ = Directory.CreateSymbolicLink(Path.Combine(active, "alias"), dependency);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><ProjectReference Include=\"alias/Dep.csproj\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Package);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "build", project, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain("alias");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies a differently cased sibling is distinct on a case sensitive filesystem.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task DifferentlyCasedSiblingProjectStopsBuildAsync()
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The Windows filesystem is usually case insensitive.");
        }

        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string sibling = Path.Combine(root, "Active");
            _ = Directory.CreateDirectory(active);
            _ = Directory.CreateDirectory(sibling);
            string siblingProject = WriteProject(sibling, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>");
            File.Move(siblingProject, Path.Combine(sibling, "External.csproj"));
            if (File.Exists(Path.Combine(active, "External.csproj")))
            {
                Assert.Skip("This filesystem is case insensitive.");
            }

            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><ProjectReference Include=\"../Active/External.csproj\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "build", project, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain(Path.Combine(sibling, "External.csproj"));
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies a workspace apostrophe cannot break generated MSBuild conditions.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task ApostropheInWorkspacePathKeepsMappingValidAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "O'Brien");
            _ = Directory.CreateDirectory(active);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "O'Brien-run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-getProperty:HexalithSourceMappingHash").ConfigureAwait(true);

            result.ExitCode.ShouldBe(0, result.Output);
            result.Output.ShouldContain(mapping.ContentHash);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies the private host exclusion uses its path, even when a mapped module shares its name.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task MappedProjectNamedLikeHostReceivesMappingAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            string project = Path.Combine(active, "Hexalith.Builds.Module.UiHost.csproj");
            await File.WriteAllTextAsync(project, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-getProperty:HexalithSourceMappingHash").ConfigureAwait(true);

            result.ExitCode.ShouldBe(0, result.Output);
            result.Output.ShouldContain(mapping.ContentHash);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies exact production layouts allow package names containing utility words.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task ProductionCandidateLayoutIgnoresDeeperMatchingScratchProjectAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string source = Path.Combine(active, "references", "Hexalith.Dep", "src");
            string production = Path.Combine(source, "libraries", "Hexalith.Dep.Archive");
            string scratch = Path.Combine(source, "libraries", "scratch", "Hexalith.Dep.Archive");
            _ = Directory.CreateDirectory(production);
            _ = Directory.CreateDirectory(scratch);
            const string projectContent = "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework><PackageId>Hexalith.Dep.Archive</PackageId></PropertyGroup></Project>";
            string expected = Path.Combine(production, "Hexalith.Dep.Archive.csproj");
            await File.WriteAllTextAsync(expected, projectContent, TestContext.Current.CancellationToken).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(scratch, "Hexalith.Dep.Archive.csproj"), projectContent, TestContext.Current.CancellationToken).ConfigureAwait(true);
            string consumer = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><PackageReference Include=\"Hexalith.Dep.Archive\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", consumer, "-target:HexalithReconcileSourceMapping", "-getItem:ProjectReference,PackageReference").ConfigureAwait(true);

            result.ExitCode.ShouldBe(0, result.Output);
            using JsonDocument output = JsonDocument.Parse(result.Output);
            output.RootElement.GetProperty("Items").GetProperty("PackageReference").GetArrayLength().ShouldBe(0);
            output.RootElement.GetProperty("Items").GetProperty("ProjectReference")[0].GetProperty("FullPath").GetString().ShouldBe(expected);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies exact utility directory roles cannot supply a mapped package candidate.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task UtilityDirectoryRolesCannotShadowProductionCandidateAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string source = Path.Combine(active, "references", "Hexalith.Dep", "src");
            string production = Path.Combine(source, "Hexalith.Dep.Tools");
            _ = Directory.CreateDirectory(production);
            const string content = "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework><PackageId>Hexalith.Dep.Tools</PackageId></PropertyGroup></Project>";
            string expected = Path.Combine(production, "Hexalith.Dep.Tools.csproj");
            await File.WriteAllTextAsync(expected, content, TestContext.Current.CancellationToken).ConfigureAwait(true);
            foreach (string utility in new[] { "tools", "samples", "evidence", "archive" })
            {
                string utilityDirectory = utility == "samples" ? Path.Combine(source, "libraries", utility) : Path.Combine(source, utility);
                _ = Directory.CreateDirectory(utilityDirectory);
                await File.WriteAllTextAsync(Path.Combine(utilityDirectory, utility + ".csproj"), content, TestContext.Current.CancellationToken).ConfigureAwait(true);
            }

            string consumer = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><PackageReference Include=\"Hexalith.Dep.Tools\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", consumer, "-target:HexalithReconcileSourceMapping", "-getItem:ProjectReference,PackageReference").ConfigureAwait(true);

            result.ExitCode.ShouldBe(0, result.Output);
            using JsonDocument output = JsonDocument.Parse(result.Output);
            output.RootElement.GetProperty("Items").GetProperty("ProjectReference")[0].GetProperty("FullPath").GetString().ShouldBe(expected);
            output.RootElement.GetProperty("Items").GetProperty("PackageReference").GetArrayLength().ShouldBe(0);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies a converted project cannot duplicate a declared package reference.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task ConvertedProjectCannotDuplicateDeclaredPackageAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            await File.WriteAllTextAsync(Path.Combine(active, "Directory.Packages.props"), "<Project><PropertyGroup><ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally></PropertyGroup><ItemGroup><PackageVersion Include=\"Hexalith.Dep.Special\" Version=\"1.0.0\" /></ItemGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string consumer = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><ProjectReference Include=\"references/Hexalith.Dep/src/Odd.csproj\" /><PackageReference Include=\"Hexalith.Dep.Special\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Package);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", consumer, "-target:HexalithReconcileSourceMapping", "-v:q").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain("Hexalith.Dep.Special");
            result.Output.ShouldContain("duplicate");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies framework-dependent packability cannot choose an outer-restore source.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task FrameworkDependentPackabilityFailsOuterReconciliationAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string source = Path.Combine(active, "references", "Hexalith.Dep", "src", "Hexalith.Dep.Contracts");
            _ = Directory.CreateDirectory(source);
            string candidate = Path.Combine(source, "Hexalith.Dep.Contracts.csproj");
            const string content = "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFrameworks>net8.0;net11.0</TargetFrameworks><PackageId>Hexalith.Dep.Contracts</PackageId><IsPackable Condition=\"'$(TargetFramework)' == 'net11.0'\">false</IsPackable></PropertyGroup></Project>";
            await File.WriteAllTextAsync(candidate, content, TestContext.Current.CancellationToken).ConfigureAwait(true);
            string consumer = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFrameworks>net8.0;net11.0</TargetFrameworks></PropertyGroup><ItemGroup><PackageReference Include=\"Hexalith.Dep.Contracts\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", consumer, "-target:HexalithReconcileSourceMapping", "-v:q").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain("framework-dependent IsPackable");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies an outer restore cannot guess a framework-dependent package identity.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task FrameworkDependentPackageIdFailsOuterReconciliationAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string source = Path.Combine(active, "references", "Hexalith.Dep", "src", "Hexalith.Dep.Contracts");
            _ = Directory.CreateDirectory(source);
            string candidate = Path.Combine(source, "Hexalith.Dep.Contracts.csproj");
            const string content = "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFrameworks>net8.0;net11.0</TargetFrameworks><PackageId Condition=\"'$(TargetFramework)' == 'net8.0'\">Hexalith.Dep.Eight</PackageId><PackageId Condition=\"'$(TargetFramework)' == 'net11.0'\">Hexalith.Dep.Ten</PackageId></PropertyGroup></Project>";
            await File.WriteAllTextAsync(candidate, content, TestContext.Current.CancellationToken).ConfigureAwait(true);
            string consumer = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFrameworks>net8.0;net11.0</TargetFrameworks></PropertyGroup><ItemGroup><PackageReference Include=\"Hexalith.Dep.Eight\" /></ItemGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", consumer, "-target:HexalithReconcileSourceMapping", "-v:q").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain("framework-dependent PackageId");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies consumer root redirects fail at the initial mapping target.</summary>
    /// <param name="property">The redirected root property.</param>
    /// <returns>A task for the assertion.</returns>
    [Theory]
    [InlineData("HexalithSourceMappingRoot")]
    [InlineData("HexalithDepRoot")]
    public async Task ConsumerCannotRedirectMappedRootsAsync(string property)
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string outside = Path.Combine(root, "outside");
            _ = Directory.CreateDirectory(active);
            _ = Directory.CreateDirectory(outside);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework><" + property + ">" + outside + "</" + property + "></PropertyGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "build", project, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain(property);
            result.Output.ShouldContain("expected '");
            result.Output.ShouldContain("but was '");
            result.Output.ShouldContain(outside);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies the observed consumer selection diagnostic names expected and actual values.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task ObservedConsumerSelectionReportsExpectedAndActualAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            await File.WriteAllTextAsync(
                Path.Combine(active, "Directory.Build.targets"),
                "<Project><PropertyGroup><_HXWObservedHexalithDepFromSource>false</_HXWObservedHexalithDepFromSource></PropertyGroup></Project>",
                TestContext.Current.CancellationToken).ConfigureAwait(true);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "build", project, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("_HXWObservedHexalithDepFromSource");
            result.Output.ShouldContain("expected 'true' but was 'false'");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies a consumer target cannot turn off reconciliation after the initial mapping guard.</summary>
    /// <param name="mode">The selected tool mode.</param>
    /// <returns>A task for the assertion.</returns>
    [Theory]
    [InlineData(WorkspaceMode.Source)]
    [InlineData(WorkspaceMode.Package)]
    public async Task ConsumerCannotDisableMappingBeforeDependencySelectionAsync(WorkspaceMode mode)
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            const string content = "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup>"
                + "<Target Name=\"DisableMapping\" BeforeTargets=\"HexalithReconcileSourceMapping\"><PropertyGroup><HexalithSourceMappingApplies>false</HexalithSourceMappingApplies></PropertyGroup></Target>"
                + "<ItemGroup><PackageReference Include=\"Hexalith.Dep.Contracts\" /></ItemGroup></Project>";
            string project = WriteProject(active, content);
            SourceMapping mapping = Mapping(active, mode);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithReconcileSourceMapping", "-v:q").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain("HexalithSourceMappingApplies");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies consumer props cannot remove the mandatory early validation import.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task DirectoryBuildPropsCannotRemoveEarlyMappingValidationAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            await File.WriteAllTextAsync(
                Path.Combine(active, "Directory.Build.props"),
                "<Project><PropertyGroup><CustomAfterMicrosoftCommonProps></CustomAfterMicrosoftCommonProps><AfterMicrosoftNETSdkTargets></AfterMicrosoftNETSdkTargets></PropertyGroup></Project>",
                TestContext.Current.CancellationToken).ConfigureAwait(true);
            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>");
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "build", project, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            File.Exists(Path.Combine(active, "obj", "project.assets.json")).ShouldBeFalse();
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies a project added by a consumer target is checked immediately before dependency resolution.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task LateProjectReferenceCannotBypassFinalValidationAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string outside = Path.Combine(root, "outside");
            _ = Directory.CreateDirectory(active);
            _ = Directory.CreateDirectory(outside);
            string outsideProject = WriteProject(outside, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>");
            const string projectContent = "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup>"
                + "<Target Name=\"AddLateReference\" BeforeTargets=\"ResolveProjectReferences\"><ItemGroup><ProjectReference Include=\"../outside/Test.csproj\" /></ItemGroup></Target></Project>";
            string project = WriteProject(active, projectContent);
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "build", project, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain(outsideProject);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies a direct duplicate is diagnosed before NuGet restore, using its effective override.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task DirectDuplicateReportsVersionOverrideBeforeRestoreAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            const string projectContent = "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup>"
                + "<ItemGroup><PackageReference Include=\"Hexalith.Dep.Contracts\" VersionOverride=\"9.9.9\" /></ItemGroup></Project>";
            string project = WriteProject(active, projectContent);
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "build", project, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW005");
            result.Output.ShouldContain("Hexalith.Dep.Contracts/9.9.9");
            File.Exists(Path.Combine(active, "obj", "project.assets.json")).ShouldBeFalse();
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies versionless package conversion requires central package management.</summary>
    /// <returns>A task for the assertion.</returns>
    [Fact]
    public async Task PackageConversionRejectsCentralManagementOptOutAsync()
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            _ = Directory.CreateDirectory(active);
            await File.WriteAllTextAsync(
                Path.Combine(active, "Directory.Packages.props"),
                "<Project><PropertyGroup><ManagePackageVersionsCentrally>false</ManagePackageVersionsCentrally></PropertyGroup><ItemGroup><PackageVersion Include=\"Hexalith.Dep.Contracts\" Version=\"1.0.0\" /></ItemGroup></Project>",
                TestContext.Current.CancellationToken).ConfigureAwait(true);
            const string projectContent = "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup>"
                + "<ItemGroup><ProjectReference Include=\"references/Hexalith.Dep/src/Hexalith.Dep.Contracts.csproj\" /></ItemGroup></Project>";
            string project = WriteProject(active, projectContent);
            SourceMapping mapping = Mapping(active, WorkspaceMode.Package);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithReconcileSourceMapping", "-v:q").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0);
            result.Output.ShouldContain("HXW006");
            result.Output.ShouldContain("ManagePackageVersionsCentrally");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies source-tree Builds hosts join source mapping and retain package isolation.</summary>
    /// <param name="mode">The selected tool mode.</param>
    /// <param name="hostName">The source-tree host project name.</param>
    /// <returns>A task for the assertion.</returns>
    [Theory]
    [InlineData(WorkspaceMode.Source, "Hexalith.Builds.Module.EventStoreHost")]
    [InlineData(WorkspaceMode.Package, "Hexalith.Builds.Module.EventStoreHost")]
    [InlineData(WorkspaceMode.Source, "Hexalith.Builds.Module.UiHost")]
    [InlineData(WorkspaceMode.Package, "Hexalith.Builds.Module.UiHost")]
    public async Task SourceTreeHostProjectsFollowMappingModeAsync(WorkspaceMode mode, string hostName)
    {
        string root = NewDirectory();
        try
        {
            string builds = Path.Combine(root, "references", "Hexalith.Builds");
            string hostDirectory = Path.Combine(builds, "src", "hosts", hostName);
            _ = Directory.CreateDirectory(hostDirectory);
            string host = Path.Combine(hostDirectory, hostName + ".csproj");
            await File.WriteAllTextAsync(host, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            SourceMappingEntry[] entries = [
                new SourceMappingEntry("Hexalith.Active", "source", root),
                new SourceMappingEntry("Hexalith.Builds", mode == WorkspaceMode.Source ? "source" : "package", mode == WorkspaceMode.Source ? builds : null),
            ];
            SourceMapping mapping = new(mode, root, "Hexalith.Active", entries, true);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult result = await RunDotnetAsync(hostDirectory, mapping, workspace, "msbuild", host, "-getProperty:HexalithSourceMappingApplies,HexalithSourceMappingHash").ConfigureAwait(true);

            result.ExitCode.ShouldBe(0, result.Output);
            using JsonDocument output = JsonDocument.Parse(result.Output);
            output.RootElement.GetProperty("Properties").GetProperty("HexalithSourceMappingApplies").GetString()
                .ShouldBe(mode == WorkspaceMode.Source ? "true" : string.Empty);
            output.RootElement.GetProperty("Properties").GetProperty("HexalithSourceMappingHash").GetString()
                .ShouldBe(mode == WorkspaceMode.Source ? mapping.ContentHash : string.Empty);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies resolver-produced canonical identity catches direct and restored transitive copies despite a renamed root.</summary>
    /// <param name="name">The checkout name.</param>
    /// <param name="transitive">Whether the duplicate arrives through a wrapper package.</param>
    /// <returns>A task for the assertion.</returns>
    [Theory]
    [InlineData("renamed-owner", false)]
    [InlineData("renamed-owner", true)]
    [InlineData("Hexalith", false)]
    [InlineData("Hexalith", true)]
    public async Task ResolvedStandaloneIdentityRejectsPackageCopiesAsync(string name, bool transitive)
    {
        string root = NewDirectory();
        try
        {
            using WorkspaceGitFixture fixture = await WorkspaceGitFixture.CreateAsync().ConfigureAwait(true);
            string active = Path.Combine(root, name);
            Directory.Move(fixture.Checkout, active);
            string manifest = WorkspaceRootResolverTests.WriteStandaloneDeclaration(active, "parties");
            SourceMapping mapping = await WorkspaceRootResolver.ResolveAsync(manifest, WorkspaceMode.Source, TestContext.Current.CancellationToken).ConfigureAwait(true);
            mapping.ActiveModule.ShouldBe("Hexalith.Parties");
            mapping.HasGit.ShouldBeTrue();
            string feed = Path.Combine(root, "feed");
            _ = Directory.CreateDirectory(feed);
            await File.WriteAllTextAsync(Path.Combine(root, "NuGet.Config"), "<configuration><config><add key=\"globalPackagesFolder\" value=\"" + Path.Combine(root, "packages") + "\" /></config><packageSources><clear /><add key=\"local\" value=\"" + feed + "\" /></packageSources></configuration>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string packageRoot = Path.Combine(root, "package");
            _ = Directory.CreateDirectory(packageRoot);
            string package = WriteProject(packageRoot, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework><PackageId>Hexalith.Parties.Contracts</PackageId><Version>1.0.0</Version></PropertyGroup></Project>");
            CompositionProcessResult packed = await RunPlainDotnetAsync(root, "pack", package, "-o", feed, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);
            packed.ExitCode.ShouldBe(0, packed.Output);
            string selected = "Hexalith.Parties.Contracts";
            if (transitive)
            {
                string wrapperRoot = Path.Combine(root, "wrapper");
                _ = Directory.CreateDirectory(wrapperRoot);
                string wrapper = WriteProject(wrapperRoot, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework><PackageId>Hexalith.Unrelated</PackageId><Version>1.0.0</Version></PropertyGroup><ItemGroup><PackageReference Include=\"Hexalith.Parties.Contracts\" Version=\"1.0.0\" /></ItemGroup></Project>");
                CompositionProcessResult wrapped = await RunPlainDotnetAsync(root, "pack", wrapper, "-o", feed, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);
                wrapped.ExitCode.ShouldBe(0, wrapped.Output);
                selected = "Hexalith.Unrelated";
            }

            string project = WriteProject(active, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><PackageReference Include=\"" + selected + "\" Version=\"1.0.0\" /></ItemGroup></Project>");
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);
            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "build", project, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);
            result.ExitCode.ShouldNotBe(0, result.Output);
            result.Output.ShouldContain("HXW005");
            result.Output.ShouldContain("Hexalith.Parties");
            result.Output.ShouldContain(active);
            result.Output.ShouldContain("Hexalith.Parties.Contracts/1.0.0");
            if (transitive)
            {
                File.Exists(Path.Combine(active, "obj", "project.assets.json")).ShouldBeTrue("an unrelated wrapper must pass the direct prefix guard before its restored duplicate refuses");
            }
        }
        finally
        {
            Directory.Delete(root, true);
        }
    }

    /// <summary>Verifies real host dependency declarations restore as Debug projects through materialized imports.</summary>
    /// <param name="hostName">The source-tree host name.</param>
    /// <param name="identity">The mapped dependency owner.</param>
    /// <param name="packageId">The declared dependency package.</param>
    /// <returns>A task for the assertion.</returns>
    [Theory]
    [InlineData("Hexalith.Builds.Module.AppHost", "Hexalith.EventStore", "Hexalith.EventStore.Aspire")]
    [InlineData("Hexalith.Builds.Module.EventStoreHost", "Hexalith.EventStore", "Hexalith.EventStore.Gateway")]
    [InlineData("Hexalith.Builds.Module.UiHost", "Hexalith.FrontComposer", "Hexalith.FrontComposer.Shell")]
    public async Task SourceHostDependencyRestoresFromMappedProjectAsync(string hostName, string identity, string packageId)
    {
        string root = NewDirectory();
        try
        {
            await File.WriteAllTextAsync(Path.Combine(root, "NuGet.Config"), "<configuration><packageSources><clear /></packageSources></configuration>", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string active = Path.Combine(root, "active");
            string host = WriteSourceHost(active, hostName, packageId);
            string dependency = WriteHostDependency(active, identity, packageId, "Selected");
            SourceMapping mapping = HostMapping(active, identity);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionProcessResult restore = await RunDotnetAsync(active, mapping, workspace, "restore", host, "-v:q", "-p:NuGetAudit=false", "-m:1").ConfigureAwait(true);
            restore.ExitCode.ShouldBe(0, restore.Output + restore.ErrorOutput);
            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "msbuild", host, "-target:HexalithValidateSourceProjectsBeforeRestore", "-getProperty:Configuration,HexalithSourceMappingHash,ProjectAssetsFile", "-getItem:ProjectReference,PackageReference").ConfigureAwait(true);
            result.ExitCode.ShouldBe(0, result.Output + result.ErrorOutput);
            using JsonDocument output = JsonDocument.Parse(result.Output);
            JsonElement properties = output.RootElement.GetProperty("Properties");
            properties.GetProperty("Configuration").GetString().ShouldBe("Debug");
            properties.GetProperty("HexalithSourceMappingHash").GetString().ShouldBe(mapping.ContentHash);
            JsonElement projects = output.RootElement.GetProperty("Items").GetProperty("ProjectReference");
            projects.GetArrayLength().ShouldBe(1);
            projects[0].GetProperty("Identity").GetString().ShouldBe(dependency);
            output.RootElement.GetProperty("Items").GetProperty("PackageReference").GetArrayLength().ShouldBe(0);
            if (hostName == "Hexalith.Builds.Module.AppHost")
            {
                projects[0].GetProperty("IsAspireProjectResource").GetString().ShouldBe("false");
            }

            using JsonDocument assets = JsonDocument.Parse(await File.ReadAllTextAsync(properties.GetProperty("ProjectAssetsFile").GetString()!, TestContext.Current.CancellationToken).ConfigureAwait(true));
            JsonProperty library = assets.RootElement.GetProperty("libraries").EnumerateObject().ShouldHaveSingleItem();
            library.Name.ShouldStartWith(packageId + "/");
            library.Value.GetProperty("type").GetString().ShouldBe("project");
            Path.GetFullPath(library.Value.GetProperty("msbuildProject").GetString()!, Path.GetDirectoryName(host)!).ShouldBe(dependency);
            assets.RootElement.GetProperty("targets").GetProperty("net11.0").EnumerateObject().ShouldHaveSingleItem()
                .Value.GetProperty("type").GetString().ShouldBe("project");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies source hosts retain categorized refusals before dependent compilation.</summary>
    /// <param name="hostName">The source-tree host name.</param>
    /// <param name="identity">The mapped dependency owner.</param>
    /// <param name="packageId">The declared dependency package.</param>
    /// <param name="defect">The invalid dependency graph.</param>
    /// <param name="diagnostic">The expected refusal category.</param>
    /// <returns>A task for the assertion.</returns>
    [Theory]
    [InlineData("Hexalith.Builds.Module.AppHost", "Hexalith.EventStore", "Hexalith.EventStore.Aspire", "missing", "HXW005")]
    [InlineData("Hexalith.Builds.Module.EventStoreHost", "Hexalith.EventStore", "Hexalith.EventStore.Gateway", "missing", "HXW005")]
    [InlineData("Hexalith.Builds.Module.UiHost", "Hexalith.FrontComposer", "Hexalith.FrontComposer.Shell", "missing", "HXW005")]
    [InlineData("Hexalith.Builds.Module.AppHost", "Hexalith.EventStore", "Hexalith.EventStore.Aspire", "ambiguous", "HXW002")]
    [InlineData("Hexalith.Builds.Module.EventStoreHost", "Hexalith.EventStore", "Hexalith.EventStore.Gateway", "ambiguous", "HXW002")]
    [InlineData("Hexalith.Builds.Module.UiHost", "Hexalith.FrontComposer", "Hexalith.FrontComposer.Shell", "ambiguous", "HXW002")]
    [InlineData("Hexalith.Builds.Module.AppHost", "Hexalith.EventStore", "Hexalith.EventStore.Aspire", "escaped", "HXW006")]
    [InlineData("Hexalith.Builds.Module.EventStoreHost", "Hexalith.EventStore", "Hexalith.EventStore.Gateway", "escaped", "HXW006")]
    [InlineData("Hexalith.Builds.Module.UiHost", "Hexalith.FrontComposer", "Hexalith.FrontComposer.Shell", "escaped", "HXW006")]
    [InlineData("Hexalith.Builds.Module.AppHost", "Hexalith.EventStore", "Hexalith.EventStore.Aspire", "mixed", "HXW005")]
    [InlineData("Hexalith.Builds.Module.EventStoreHost", "Hexalith.EventStore", "Hexalith.EventStore.Gateway", "mixed", "HXW005")]
    [InlineData("Hexalith.Builds.Module.UiHost", "Hexalith.FrontComposer", "Hexalith.FrontComposer.Shell", "mixed", "HXW005")]
    public async Task SourceHostInvalidDependencyStopsBeforeCompilationAsync(string hostName, string identity, string packageId, string defect, string diagnostic)
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string host = WriteSourceHost(active, hostName, packageId);
            string dependency = WriteHostDependency(active, identity, packageId, "Selected");
            XDocument project = XDocument.Load(host);
            if (defect == "missing")
            {
                File.Delete(dependency);
            }
            else if (defect == "ambiguous")
            {
                _ = WriteHostDependency(active, identity, packageId, "Other");
            }
            else if (defect == "escaped")
            {
                string outside = Path.Combine(root, "outside");
                _ = Directory.CreateDirectory(outside);
                string escaped = WriteProject(outside, "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>");
                project.Root!.Add(new XElement("ItemGroup", new XElement("ProjectReference", new XAttribute("Include", escaped))));
            }
            else
            {
                project.Root!.Add(new XElement("ItemGroup", new XElement("PackageReference", new XAttribute("Include", "Hexalith.Active.Unexpected"), new XAttribute("VersionOverride", "9.9.9"))));
            }

            project.Save(host);
            string marker = Path.Combine(root, "dependent-compile.txt");
            if (File.Exists(dependency))
            {
                XDocument candidate = XDocument.Load(dependency);
                candidate.Root!.Add(new XElement("Target", new XAttribute("Name", "RecordCompilation"), new XAttribute("BeforeTargets", "CoreCompile"), new XElement("WriteLinesToFile", new XAttribute("File", marker), new XAttribute("Lines", "compiled"))));
                candidate.Save(dependency);
            }

            SourceMapping mapping = HostMapping(active, identity);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);
            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "build", host, "-v:q", "-p:NuGetAudit=false", "-m:1").ConfigureAwait(true);

            result.ExitCode.ShouldNotBe(0, result.Output + result.ErrorOutput);
            (result.Output + result.ErrorOutput).ShouldContain(diagnostic);
            File.Exists(marker).ShouldBeFalse("the invalid graph must refuse before dependent compilation");
            File.Exists(Path.Combine(Path.GetDirectoryName(host)!, "obj", "project.assets.json")).ShouldBeFalse();
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies forwarded selections are canonical before child evaluation, restore and build.</summary>
    /// <param name="relative">Whether the root uses relative segments.</param>
    /// <param name="mixed">Whether a second mapping entry comes from packages.</param>
    /// <param name="escaped">Whether the canonical root contains a literal percent escape.</param>
    /// <returns>The forwarded graph assertion.</returns>
    [Theory]
    [InlineData(false, false, false)]
    [InlineData(true, false, false)]
    [InlineData(false, true, false)]
    [InlineData(true, true, false)]
    [InlineData(false, false, true)]
    [InlineData(true, false, true)]
    public async Task ForwardedMappedSelectionsRestoreWithCanonicalChildValuesAsync(bool relative, bool mixed, bool escaped)
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string dependency = Path.Combine(active, "references", escaped ? "Hexalith.Dep%20" : "Hexalith.Dep");
            _ = Directory.CreateDirectory(dependency);

            // Keep SDK project paths ordinary while a mapped root makes the literal-escape round trip.
            string childDirectory = Path.Combine(escaped ? active : dependency, "src", "Child");
            _ = Directory.CreateDirectory(childDirectory);
            string child = Path.Combine(childDirectory, "Child.csproj");
            string observed = Path.Combine(root, "child-values.txt");
            new XDocument(new XElement("Project", new XAttribute("Sdk", "Microsoft.NET.Sdk"), new XElement("PropertyGroup", new XElement("TargetFramework", "net11.0")), new XElement("Target", new XAttribute("Name", "ObserveChild"), new XAttribute("BeforeTargets", "CoreCompile"), new XElement("WriteLinesToFile", new XAttribute("File", observed), new XAttribute("Overwrite", "true"), new XAttribute("Lines", "$(HexalithDepRoot)|$(HexalithDepFromSource)|$(Configuration)|$(Version)|$(HexalithOtherFromSource)"))))).Save(child);
            string forwarded = relative ? Path.GetRelativePath(active, dependency) + "/src/../" : dependency + Path.DirectorySeparatorChar;
            string properties = "HexalithDepRoot=" + forwarded + ";HexalithDepFromSource=true;Version=1.0.0;HexalithOtherFromSource=" + (mixed ? "false" : "true");
            string authoredProperties = properties.Replace("%", "%25", StringComparison.Ordinal);
            string project = WriteProject(active, new XDocument(new XElement("Project", new XAttribute("Sdk", "Microsoft.NET.Sdk"), new XElement("PropertyGroup", new XElement("TargetFramework", "net11.0")), new XElement("ItemGroup", new XElement("PackageVersion", new XAttribute("Include", "Child"), new XAttribute("Version", "1.0.0")), new XElement("ProjectReference", new XAttribute("Include", ProjectCollection.Escape(child)), new XAttribute("AdditionalProperties", authoredProperties), new XAttribute("IsAspireProjectResource", "false"))))).ToString());
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source) with
            {
                Entries = [new("Hexalith.Active", "source", active), new("Hexalith.Dep", "source", dependency), new("Hexalith.Other", mixed ? "package" : "source", mixed ? null : active)],
            };
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);
            CompositionProcessResult selected = await RunDotnetAsync(active, mapping, workspace, "msbuild", project, "-target:HexalithReconcileSourceMapping", "-getItem:ProjectReference").ConfigureAwait(true);
            selected.ExitCode.ShouldBe(0, selected.Output + selected.ErrorOutput);
            using JsonDocument items = JsonDocument.Parse(selected.Output);
            JsonElement reference = items.RootElement.GetProperty("Items").GetProperty("ProjectReference")[0];
            reference.GetProperty("AdditionalProperties").GetString().ShouldBe(properties.Replace(forwarded, dependency, StringComparison.Ordinal));
            reference.GetProperty("IsAspireProjectResource").GetString().ShouldBe("false");
            XDocument.Load(project).Descendants("ProjectReference").Single().Attribute("AdditionalProperties")!.Value.ShouldBe(authoredProperties);
            CompositionProcessResult built = await RunDotnetAsync(active, mapping, workspace, "build", project, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);
            built.ExitCode.ShouldBe(0, built.Output + built.ErrorOutput);
            (await File.ReadAllTextAsync(observed, TestContext.Current.CancellationToken).ConfigureAwait(true)).Trim().ShouldBe(dependency + "|true|Debug|1.0.0|" + (mixed ? "false" : "true"));
            using JsonDocument assets = JsonDocument.Parse(await File.ReadAllTextAsync(Path.Combine(active, "obj", "project.assets.json"), TestContext.Current.CancellationToken).ConfigureAwait(true));
            assets.RootElement.GetProperty("libraries").EnumerateObject().ShouldAllBe(item => item.Value.GetProperty("type").GetString() == "project");

            TaskItem input = new(ProjectCollection.Escape(child));
            ((ITaskItem2)input).SetMetadataValueLiteral("AdditionalProperties", properties.Replace(forwarded, dependency + Path.DirectorySeparatorChar, StringComparison.Ordinal));
            input.SetMetadata("IsAspireProjectResource", "false");
            TaskItem version = new("Child");
            version.SetMetadata("Version", "1.0.0");
            SourceMappingReconciliationTask task = new() { BuildEngine = new CatalogTestBuildEngine(), MappingFile = Path.Combine(workspace, "source-mapping", "mapping.json"), MappingHash = mapping.ContentHash, Projects = [input], PackageVersions = [version] };
            string original = input.GetMetadata("AdditionalProperties");
            task.Execute().ShouldBeTrue();
            input.GetMetadata("AdditionalProperties").ShouldBe(original);
            task.SelectedProjects[0].ShouldNotBeSameAs(input);
            string canonical = original.Replace(dependency + Path.DirectorySeparatorChar, dependency, StringComparison.Ordinal);
            task.SelectedProjects[0].GetMetadata("AdditionalProperties").ShouldBe(canonical);
            TaskItem copied = new(task.SelectedProjects[0]);
            copied.GetMetadata("AdditionalProperties").ShouldBe(canonical);
            new TaskItem(copied).GetMetadata("AdditionalProperties").ShouldBe(canonical);
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    /// <summary>Verifies unsafe assignments refuse before any dependent evaluation or restore output.</summary>
    /// <param name="properties">The untrusted assignments.</param>
    /// <returns>The early refusal assertion.</returns>
    [Theory]
    [InlineData("Unknown=value")]
    [InlineData(";;;")]
    [InlineData("HexalithDepRoot")]
    [InlineData("HexalithDepRoot=")]
    [InlineData("HexalithDepFromSource=true;HexalithDepFromSource=true")]
    [InlineData("HexalithDepFromSource=true;hexalithdepfromsource=false")]
    [InlineData("HexalithUnmappedRoot=elsewhere")]
    [InlineData("HexalithDepFromSource=false")]
    [InlineData("Configuration=Debug")]
    [InlineData("Configuration=Release")]
    [InlineData("Version=9.9.9")]
    [InlineData("HexalithDepFromSource=true;;Version=1.0.0")]
    [InlineData(";HexalithDepFromSource=true")]
    [InlineData("HexalithDepFromSource=true;")]
    [InlineData("HexalithDepRoot=../outside")]
    [InlineData("HexalithDepRoot=references/escape")]
    public async Task UnsafeForwardedAssignmentsStopBeforeChildEvaluationAsync(string properties)
    {
        string root = NewDirectory();
        try
        {
            string active = Path.Combine(root, "active");
            string dependency = Path.Combine(active, "references", "Hexalith.Dep");
            _ = Directory.CreateDirectory(dependency);
            _ = Directory.CreateDirectory(Path.Combine(root, "outside"));
            if (properties == "HexalithDepRoot=references/escape")
            {
                try
                {
                    _ = Directory.CreateSymbolicLink(Path.Combine(active, "references", "escape"), Path.Combine(root, "outside"));
                }
                catch (Exception exception) when (exception is UnauthorizedAccessException or IOException or PlatformNotSupportedException)
                {
                    Assert.Skip("The escape case requires symbolic-link support: " + exception.Message);
                }
            }

            string child = Path.Combine(dependency, "Child.csproj");
            const string marker = "HXW_CHILD_EVALUATION_PROBE";

            // Int32.Parse is permitted by ordinary MSBuild property-function restrictions.
            // Its deterministic evaluation failure avoids quoting fixture paths or enabling arbitrary functions.
            new XDocument(new XElement("Project", new XAttribute("Sdk", "Microsoft.NET.Sdk"), new XElement("PropertyGroup", new XElement("TargetFramework", "net11.0"), new XElement("Observed", "$([System.Int32]::Parse('" + marker + "'))")))).Save(child);
            string project = WriteProject(active, new XDocument(new XElement("Project", new XAttribute("Sdk", "Microsoft.NET.Sdk"), new XElement("PropertyGroup", new XElement("TargetFramework", "net11.0")), new XElement("ItemGroup", new XElement("PackageVersion", new XAttribute("Include", "Child"), new XAttribute("Version", "1.0.0")), new XElement("ProjectReference", new XAttribute("Include", child), new XAttribute("AdditionalProperties", properties))))).ToString());
            SourceMapping mapping = Mapping(active, WorkspaceMode.Source);
            string workspace = Path.Combine(root, "run");
            await SourceMappingMaterializer.WriteAsync(mapping, workspace, TestContext.Current.CancellationToken).ConfigureAwait(true);
            CompositionProcessResult control = await RunDotnetAsync(active, mapping, workspace, "msbuild", child, "-nologo", "-getProperty:Observed").ConfigureAwait(true);
            control.ExitCode.ShouldNotBe(0, control.Output + control.ErrorOutput);
            (control.Output + control.ErrorOutput).ShouldContain("MSB4184");
            (control.Output + control.ErrorOutput).ShouldContain(marker);
            CompositionProcessResult result = await RunDotnetAsync(active, mapping, workspace, "build", project, "-v:q", "-p:NuGetAudit=false").ConfigureAwait(true);
            result.ExitCode.ShouldNotBe(0, result.Output + result.ErrorOutput);
            (result.Output + result.ErrorOutput).ShouldContain("HXW006");
            (result.Output + result.ErrorOutput).Contains(marker, StringComparison.Ordinal).ShouldBeFalse("unsafe metadata must refuse before the demonstrated child evaluation");
            File.Exists(Path.Combine(active, "obj", "project.assets.json")).ShouldBeFalse();
            File.Exists(Path.Combine(dependency, "obj", "project.assets.json")).ShouldBeFalse();
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    private static SourceMapping HostMapping(string root, string dependencyIdentity) => new(
        WorkspaceMode.Source,
        root,
        "Hexalith.Active",
        [
            new SourceMappingEntry("Hexalith.Active", "source", root),
            new SourceMappingEntry("Hexalith.Builds", "source", Path.Combine(root, "references", "Hexalith.Builds")),
            new SourceMappingEntry(dependencyIdentity, "source", Path.Combine(root, "references", dependencyIdentity)),
        ],
        true);

    private static string WriteSourceHost(string root, string hostName, string packageId)
    {
        string realProject = Path.Combine(CompositionTestFiles.RepositoryRoot(), "src", "hosts", hostName, hostName + ".csproj");
        XElement dependency = XDocument.Load(realProject).Descendants("PackageReference").Single(item => (string?)item.Attribute("Include") == packageId);
        if (hostName == "Hexalith.Builds.Module.AppHost")
        {
            ((string?)dependency.Attribute("IsAspireProjectResource")).ShouldBe("false");
        }

        string directory = Path.Combine(root, "references", "Hexalith.Builds", "src", "hosts", hostName);
        _ = Directory.CreateDirectory(directory);
        string project = Path.Combine(directory, hostName + ".csproj");
        new XDocument(new XElement("Project", new XAttribute("Sdk", "Microsoft.NET.Sdk"), new XElement("PropertyGroup", new XElement("TargetFramework", "net11.0")), new XElement("ItemGroup", new XElement(dependency)))).Save(project);
        return project;
    }

    private static string WriteHostDependency(string root, string identity, string packageId, string name)
    {
        string directory = Path.Combine(root, "references", identity, "src", name);
        _ = Directory.CreateDirectory(directory);
        string project = Path.Combine(directory, name + ".csproj");
        new XDocument(new XElement("Project", new XAttribute("Sdk", "Microsoft.NET.Sdk"), new XElement("PropertyGroup", new XElement("TargetFramework", "net11.0"), new XElement("PackageId", new XAttribute("Condition", "'$(Configuration)' == 'Debug'"), packageId)))).Save(project);
        return project;
    }

    private static SourceMapping Mapping(string root, WorkspaceMode mode) => new(
        mode,
        root,
        "Hexalith.Active",
        [
            new SourceMappingEntry("Hexalith.Active", "source", root),
            mode == WorkspaceMode.Source
                ? new SourceMappingEntry("Hexalith.Dep", "source", Path.Combine(root, "references", "Hexalith.Dep"))
                : new SourceMappingEntry("Hexalith.Dep", "package", null),
        ],
        true);

    private static string NewDirectory()
    {
        string path = Path.Combine(Path.GetTempPath(), "hexalith-msbuild-tests", "O'Brien-" + Guid.NewGuid().ToString("N"));
        _ = Directory.CreateDirectory(path);
        return path;
    }

    private static string WriteProject(string directory, string content)
    {
        string path = Path.Combine(directory, "Test.csproj");
        File.WriteAllText(path, content);
        return path;
    }

    private static Task<CompositionProcessResult> RunDotnetAsync(string directory, SourceMapping mapping, string workspace, params string[] arguments) =>
        RunProcessAsync(directory, SourceMappingMaterializer.Environment(mapping, workspace), arguments);

    private static Task<CompositionProcessResult> RunPlainDotnetAsync(string directory, params string[] arguments) =>
        RunProcessAsync(directory, null, arguments);

    private static Task<CompositionProcessResult> RunProcessAsync(string directory, IReadOnlyDictionary<string, string>? environment, params string[] arguments) =>
        CompositionProcess.RunAsync(
            CompositionSdkProcess.CreateStartInfo(arguments, directory, environment),
            TimeSpan.FromMinutes(2),
            TestContext.Current.CancellationToken);
}
