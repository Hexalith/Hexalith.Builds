// <copyright file="PackagedPlatformLoaderClosureTests.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.ModuleTool.Tests;

using System.Diagnostics;
using System.IO.Compression;
using System.Reflection;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using System.Xml.Linq;

using Hexalith.Builds.Tooling.Runtime;

using Shouldly;

using Xunit;

/// <summary>
/// Verifies the real packaged <c>Hexalith.Builds.Module.Cli</c> child AppHost resolves the current-catalog
/// extension closure and fails closed when a required extension or packaged host assembly is missing.
/// </summary>
/// <param name="packagedFixture">The shared packaged CLI fixture initialized once for this test class.</param>
[Collection(nameof(PlatformManifestTestGrouping))]
public sealed partial class PackagedPlatformLoaderClosureTests(PackagedPlatformLoaderClosureTests.PackagedCliFixture packagedFixture)
    : IClassFixture<PackagedPlatformLoaderClosureTests.PackagedCliFixture>
{
    private const string _validationRunId = "0123456789abcdef0123456789abcdef";

    private static readonly string[] _extensionAssemblyIds =
    [
        "Microsoft.Extensions.Configuration",
        "Microsoft.Extensions.Configuration.Abstractions",
        "Microsoft.Extensions.DependencyInjection",
        "Microsoft.Extensions.DependencyInjection.Abstractions",
        "Microsoft.Extensions.Options",
    ];

    private static readonly string[] _frameworkExtensionIds =
    [
        "Microsoft.Extensions.Configuration",
        "Microsoft.Extensions.DependencyInjection",
    ];

    private static readonly JsonSerializerOptions _indentedJsonOptions = new() { WriteIndented = true };

    /// <summary>
    /// Packs the real CLI tool, extracts its <c>g4-host</c> payload, compiles the Platform loader fixture offline,
    /// and verifies <c>--validate-platform</c> loads the exact Tooling contract and current-catalog extension closure.
    /// </summary>
    /// <returns>A task representing the asynchronous test assertions.</returns>
    [Fact]
    public async Task PackagedChildAppHostValidatesCurrentCatalogExtensionClosureAsync()
    {
        CancellationToken cancellationToken = TestContext.Current.CancellationToken;
        string scratch = CompositionTestFiles.CreateDirectory();
        try
        {
            string rootToolingHash = ComputeSha256Hex(packagedFixture.RootToolingPath);
            string hostToolingHash = ComputeSha256Hex(packagedFixture.HostToolingPath);
            hostToolingHash.ShouldBe(rootToolingHash);

            string expectedToolingIdentity = AssemblyName.GetAssemblyName(packagedFixture.RootToolingPath).FullName;
            IReadOnlyList<ExpectedExtension> expectedClosure = await ResolveExpectedExtensionClosureAsync(
                packagedFixture.RepositoryRoot,
                packagedFixture.HostDirectory,
                cancellationToken).ConfigureAwait(true);

            string workspace = Path.Combine(scratch, "workspace-positive");
            CompositionProcessResult validation = await InvokeValidatePlatformAsync(
                packagedFixture.HostDirectory,
                packagedFixture.ModelAssemblyPath,
                workspace,
                cancellationToken).ConfigureAwait(true);

            validation.ExitCode.ShouldBe(0, validation.Output + Environment.NewLine + validation.ErrorOutput);

            string loadedContractPath = Path.Combine(workspace, "loaded-contract.json");
            File.Exists(loadedContractPath).ShouldBeTrue("Validation must record the loaded Tooling contract.");
            using (JsonDocument contractDocument = JsonDocument.Parse(await File.ReadAllTextAsync(loadedContractPath, cancellationToken).ConfigureAwait(true)))
            {
                contractDocument.RootElement.GetProperty("identity").GetString().ShouldBe(expectedToolingIdentity);
                Path.GetFullPath(contractDocument.RootElement.GetProperty("path").GetString()!)
                    .ShouldBe(Path.GetFullPath(packagedFixture.HostToolingPath));
            }

            string loadedExtensionsPath = Path.Combine(workspace, "loaded-extensions.json");
            File.Exists(loadedExtensionsPath).ShouldBeTrue("Validation must record every loaded extension assembly.");
            using (JsonDocument extensionsDocument = JsonDocument.Parse(await File.ReadAllTextAsync(loadedExtensionsPath, cancellationToken).ConfigureAwait(true)))
            {
                JsonElement[] observedExtensions = [.. extensionsDocument.RootElement.EnumerateArray()];
                observedExtensions.Length.ShouldBe(expectedClosure.Count);
                foreach (ExpectedExtension expected in expectedClosure)
                {
                    JsonElement[] matches = [.. observedExtensions.Where(item => string.Equals(item.GetProperty("name").GetString(), expected.Name, StringComparison.Ordinal))];
                    matches.Length.ShouldBe(1, $"Expected exactly one loaded extension record for '{expected.Name}'.");
                    matches[0].GetProperty("identity").GetString().ShouldBe(expected.Identity);
                    Path.GetFullPath(matches[0].GetProperty("path").GetString()!)
                        .ShouldBe(Path.GetFullPath(expected.Path));
                }
            }

            File.Exists(Path.Combine(workspace, "readiness.json")).ShouldBeFalse("Validation must not write runtime readiness.");
            File.Exists(Path.Combine(workspace, "startup-attempted")).ShouldBeFalse("Validation must not attempt runtime startup.");
        }
        finally
        {
            CompositionTestFiles.Delete(scratch);
        }
    }

    /// <summary>
    /// Removes the <c>Microsoft.Extensions.Configuration</c>/<c>DependencyInjection</c> closure from a copied
    /// packaged <c>g4-host</c> layout and verifies both closure resolution and <c>--validate-platform</c> fail closed.
    /// </summary>
    /// <returns>A task representing the asynchronous test assertions.</returns>
    [Fact]
    public async Task PackagedChildAppHostFailsClosedWhenExtensionClosureIsMissingAsync()
    {
        CancellationToken cancellationToken = TestContext.Current.CancellationToken;
        string scratch = CompositionTestFiles.CreateDirectory();
        try
        {
            string mutatedPayload = Path.Combine(scratch, "mutated-missing-extension");
            CopyDirectory(packagedFixture.PayloadDirectory, mutatedPayload);
            string mutatedHostDirectory = Path.Combine(mutatedPayload, "g4-host");

            foreach (string id in _frameworkExtensionIds)
            {
                string localExtension = Path.Combine(mutatedHostDirectory, id + ".dll");
                if (File.Exists(localExtension))
                {
                    File.Delete(localExtension);
                }
            }

            RemoveSharedFrameworkDeclaration(
                Path.Combine(mutatedHostDirectory, "Hexalith.Builds.Module.AppHost.runtimeconfig.json"),
                "Microsoft.AspNetCore.App");

            _ = await Should.ThrowAsync<InvalidOperationException>(() =>
                ResolveExpectedExtensionClosureAsync(packagedFixture.RepositoryRoot, mutatedHostDirectory, cancellationToken)).ConfigureAwait(true);

            string workspace = Path.Combine(scratch, "workspace-missing-extension");
            CompositionProcessResult validation = await InvokeValidatePlatformAsync(
                mutatedHostDirectory,
                packagedFixture.ModelAssemblyPath,
                workspace,
                cancellationToken).ConfigureAwait(true);

            validation.ExitCode.ShouldNotBe(0);
            string diagnostic = validation.Output + Environment.NewLine + validation.ErrorOutput;
            diagnostic.ShouldContain("Microsoft.Extensions.Configuration", Case.Sensitive);
            File.Exists(Path.Combine(workspace, "loaded-extensions.json")).ShouldBeFalse();
            File.Exists(Path.Combine(workspace, "loaded-contract.json")).ShouldBeFalse();
            File.Exists(Path.Combine(workspace, "readiness.json")).ShouldBeFalse();
            File.Exists(Path.Combine(workspace, "startup-attempted")).ShouldBeFalse();
        }
        finally
        {
            CompositionTestFiles.Delete(scratch);
        }
    }

    /// <summary>
    /// Removes a required packaged assembly directly from a copied <c>g4-host</c> directory and verifies
    /// <c>--validate-platform</c> fails closed without claiming success.
    /// </summary>
    /// <returns>A task representing the asynchronous test assertions.</returns>
    [Fact]
    public async Task PackagedChildAppHostFailsClosedWhenPackagedHostAssemblyIsMissingAsync()
    {
        CancellationToken cancellationToken = TestContext.Current.CancellationToken;
        string scratch = CompositionTestFiles.CreateDirectory();
        try
        {
            string mutatedPayload = Path.Combine(scratch, "mutated-missing-host-assembly");
            CopyDirectory(packagedFixture.PayloadDirectory, mutatedPayload);
            string mutatedHostDirectory = Path.Combine(mutatedPayload, "g4-host");

            string removedAssembly = Path.Combine(mutatedHostDirectory, "CommunityToolkit.Aspire.Hosting.Dapr.dll");
            File.Exists(removedAssembly).ShouldBeTrue("Expected packaged g4-host to contain CommunityToolkit.Aspire.Hosting.Dapr.dll.");
            File.Delete(removedAssembly);

            string workspace = Path.Combine(scratch, "workspace-missing-host-assembly");
            CompositionProcessResult validation = await InvokeValidatePlatformAsync(
                mutatedHostDirectory,
                packagedFixture.ModelAssemblyPath,
                workspace,
                cancellationToken).ConfigureAwait(true);

            validation.ExitCode.ShouldNotBe(0);
            string diagnostic = validation.Output + Environment.NewLine + validation.ErrorOutput;
            diagnostic.ShouldContain("CommunityToolkit.Aspire.Hosting.Dapr", Case.Sensitive);
            File.Exists(Path.Combine(workspace, "loaded-extensions.json")).ShouldBeFalse();
            File.Exists(Path.Combine(workspace, "loaded-contract.json")).ShouldBeFalse();
            File.Exists(Path.Combine(workspace, "readiness.json")).ShouldBeFalse();
            File.Exists(Path.Combine(workspace, "startup-attempted")).ShouldBeFalse();
        }
        finally
        {
            CompositionTestFiles.Delete(scratch);
        }
    }

    [GeneratedRegex(@"^([^ ]+) ([^ ]+) \[(.+)\]$", RegexOptions.CultureInvariant)]
    private static partial Regex RuntimeLinePattern();

    private static async Task<PackagedFixture> PreparePackagedFixtureAsync(string scratch, CancellationToken cancellationToken)
    {
        string repositoryRoot = CompositionTestFiles.RepositoryRoot();
        await EnsureReleasePackInputsAsync(repositoryRoot, cancellationToken).ConfigureAwait(true);

        string packageOutput = Path.Combine(scratch, "packages");
        string publishDirectory = Path.Combine(scratch, "cli-publish") + Path.DirectorySeparatorChar;
        string nuspecDirectory = Path.Combine(scratch, "cli-nuspec") + Path.DirectorySeparatorChar;
        string intermediateDirectory = Path.Combine(scratch, "cli-obj") + Path.DirectorySeparatorChar;
        _ = Directory.CreateDirectory(packageOutput);
        _ = Directory.CreateDirectory(publishDirectory);
        _ = Directory.CreateDirectory(nuspecDirectory);

        string sourceIntermediate = Path.Combine(repositoryRoot, "src", "libraries", "Hexalith.Builds.Module.Cli", "obj", "Release", "net11.0");
        CopyDirectory(sourceIntermediate, intermediateDirectory);

        string cliProject = Path.Combine(repositoryRoot, "src", "libraries", "Hexalith.Builds.Module.Cli", "Hexalith.Builds.Module.Cli.csproj");
        CompositionProcessResult pack = await CompositionProcess.RunAsync(
            CompositionProcess.CreateStartInfo(
                "dotnet",
                [
                    "pack",
                    cliProject,
                    "--configuration",
                    "Release",
                    "--no-build",
                    "--output",
                    packageOutput,
                    "-p:GeneratePackageOnBuild=false",
                    "-p:IDEBuild=false",
                    "-p:UseHexalithProjectReferences=false",
                    "-p:IntermediateOutputPath=" + intermediateDirectory,
                    "-p:PublishDir=" + publishDirectory,
                    "-p:NuspecOutputPath=" + nuspecDirectory,
                    "-p:UseSharedCompilation=false",
                    "-m:1",
                    "-nr:false",
                ],
                repositoryRoot,
                null),
            TimeSpan.FromMinutes(2),
            cancellationToken).ConfigureAwait(true);
        pack.ExitCode.ShouldBe(0, pack.Output + Environment.NewLine + pack.ErrorOutput);

        string[] nupkgs = Directory.GetFiles(packageOutput, "Hexalith.Builds.Module.Cli.*.nupkg");
        nupkgs.Length.ShouldBe(1, "Expected exactly one packed Hexalith.Builds.Module.Cli .nupkg.");

        string extracted = Path.Combine(scratch, "extracted");
        await ZipFile.ExtractToDirectoryAsync(nupkgs[0], extracted, cancellationToken).ConfigureAwait(true);

        string payloadDirectory = Path.Combine(extracted, "tools", "net11.0", "any");
        string hostDirectory = Path.Combine(payloadDirectory, "g4-host");
        string hostAssemblyPath = Path.Combine(hostDirectory, "Hexalith.Builds.Module.AppHost.dll");
        string rootToolingPath = Path.Combine(payloadDirectory, "Hexalith.Builds.Tooling.dll");
        string hostToolingPath = Path.Combine(hostDirectory, "Hexalith.Builds.Tooling.dll");

        File.Exists(hostAssemblyPath).ShouldBeTrue($"Package omitted '{hostAssemblyPath}'.");
        File.Exists(rootToolingPath).ShouldBeTrue($"Package omitted '{rootToolingPath}'.");
        File.Exists(hostToolingPath).ShouldBeTrue($"Package omitted '{hostToolingPath}'.");

        string modelAssemblyPath = await BuildPlatformLoaderFixtureAsync(repositoryRoot, payloadDirectory, scratch, cancellationToken).ConfigureAwait(true);
        return new PackagedFixture(
            repositoryRoot,
            payloadDirectory,
            hostDirectory,
            hostAssemblyPath,
            rootToolingPath,
            hostToolingPath,
            modelAssemblyPath);
    }

    private static async Task EnsureReleasePackInputsAsync(string repositoryRoot, CancellationToken cancellationToken)
    {
        string[] requiredOutputs =
        [
            Path.Combine(repositoryRoot, "src", "hosts", "Hexalith.Builds.Module.AppHost", "bin", "Release", "net11.0", "Hexalith.Builds.Module.AppHost.dll"),
            Path.Combine(repositoryRoot, "src", "hosts", "Hexalith.Builds.Module.EventStoreHost", "bin", "Release", "net11.0", "Hexalith.Builds.Module.EventStoreHost.dll"),
            Path.Combine(repositoryRoot, "src", "hosts", "Hexalith.Builds.Module.UiHost", "bin", "Release", "net11.0", "Hexalith.Builds.Module.UiHost.dll"),
            Path.Combine(repositoryRoot, "src", "libraries", "Hexalith.Builds.Module.Cli", "bin", "Release", "net11.0", "Hexalith.Builds.Module.Cli.dll"),
        ];
        if (requiredOutputs.All(File.Exists))
        {
            return;
        }

        string nugetCiConfig = Path.Combine(repositoryRoot, "NuGet.ci.Config");
        List<string> commonBuildProperties =
        [
            "--configuration",
            "Release",
            "-p:UseHexalithProjectReferences=false",
            "-p:UseSharedCompilation=false",
            "-m:1",
            "-nr:false",
        ];
        if (File.Exists(nugetCiConfig))
        {
            commonBuildProperties.Add("-p:RestoreConfigFile=" + nugetCiConfig);
        }

        string appHostProject = Path.Combine(repositoryRoot, "src", "hosts", "Hexalith.Builds.Module.AppHost", "Hexalith.Builds.Module.AppHost.csproj");
        CompositionProcessResult hostBuild = await CompositionProcess.RunAsync(
            CompositionProcess.CreateStartInfo(
                "dotnet",
                ["build", appHostProject, .. commonBuildProperties],
                repositoryRoot,
                null),
            TimeSpan.FromMinutes(3),
            cancellationToken).ConfigureAwait(true);
        hostBuild.ExitCode.ShouldBe(0, hostBuild.Output + Environment.NewLine + hostBuild.ErrorOutput);

        string cliProject = Path.Combine(repositoryRoot, "src", "libraries", "Hexalith.Builds.Module.Cli", "Hexalith.Builds.Module.Cli.csproj");
        CompositionProcessResult cliBuild = await CompositionProcess.RunAsync(
            CompositionProcess.CreateStartInfo(
                "dotnet",
                ["build", cliProject, .. commonBuildProperties],
                repositoryRoot,
                null),
            TimeSpan.FromMinutes(3),
            cancellationToken).ConfigureAwait(true);
        cliBuild.ExitCode.ShouldBe(0, cliBuild.Output + Environment.NewLine + cliBuild.ErrorOutput);
    }

    private static async Task<string> BuildPlatformLoaderFixtureAsync(
        string repositoryRoot,
        string payloadDirectory,
        string scratch,
        CancellationToken cancellationToken)
    {
        string fixtureDirectory = Path.Combine(scratch, "fixture");
        _ = Directory.CreateDirectory(fixtureDirectory);
        string sourceFixture = Path.Combine(repositoryRoot, "test", "fixtures", "module", "platform-loader");
        foreach (string file in Directory.EnumerateFiles(sourceFixture))
        {
            string extension = Path.GetExtension(file);
            if (string.Equals(extension, ".cs", StringComparison.OrdinalIgnoreCase)
                || string.Equals(extension, ".csproj", StringComparison.OrdinalIgnoreCase))
            {
                File.Copy(file, Path.Combine(fixtureDirectory, Path.GetFileName(file)));
            }
        }

        string nugetConfig = Path.Combine(fixtureDirectory, "NuGet.Config");
        await File.WriteAllTextAsync(
            nugetConfig,
            "<configuration><packageSources><clear /></packageSources></configuration>",
            cancellationToken).ConfigureAwait(true);

        string fixtureProject = Path.Combine(fixtureDirectory, "Hexalith.Platform.Composition.csproj");
        CompositionProcessResult build = await CompositionSdkProcess.RunAsync(
            fixtureDirectory,
            null,
            "build",
            fixtureProject,
            "-c",
            "Debug",
            "--configfile",
            nugetConfig,
            "-p:ToolPayload=" + payloadDirectory,
            "-p:ImportDirectoryBuildProps=false",
            "-p:ImportDirectoryBuildTargets=false",
            "-p:ImportDirectoryPackagesProps=false").ConfigureAwait(true);
        build.ExitCode.ShouldBe(0, build.Output + Environment.NewLine + build.ErrorOutput);

        string assemblyPath = Path.Combine(fixtureDirectory, "bin", "Debug", "net11.0", "Hexalith.Platform.Composition.dll");
        File.Exists(assemblyPath).ShouldBeTrue($"Loader fixture did not produce '{assemblyPath}'.");
        return assemblyPath;
    }

    private static async Task<IReadOnlyList<ExpectedExtension>> ResolveExpectedExtensionClosureAsync(
        string repositoryRoot,
        string hostDirectory,
        CancellationToken cancellationToken)
    {
        string catalogPath = Path.Combine(repositoryRoot, "Props", "Directory.Packages.props");
        XDocument catalog = XDocument.Load(catalogPath);
        XElement[] packageVersions = [.. catalog.Root!.Elements("ItemGroup").Elements("PackageVersion")];

        string runtimeConfigPath = Path.Combine(hostDirectory, "Hexalith.Builds.Module.AppHost.runtimeconfig.json");
        IReadOnlyList<(string Name, Version RequiredVersion)> declaredFrameworks = ReadDeclaredFrameworks(
            await File.ReadAllTextAsync(runtimeConfigPath, cancellationToken).ConfigureAwait(true));
        IReadOnlyList<InstalledRuntime> installedRuntimes = await ListInstalledRuntimesAsync(repositoryRoot, cancellationToken).ConfigureAwait(true);

        List<ExpectedExtension> closure = [];
        foreach (string id in _extensionAssemblyIds)
        {
            XElement[] selections = [.. packageVersions.Where(element => string.Equals(element.Attribute("Include")?.Value, id, StringComparison.Ordinal))];
            if (selections.Length != 1)
            {
                throw new InvalidOperationException($"Catalog must select exactly one '{id}' dependency.");
            }

            Version catalogVersion = Version.Parse(selections[0].Attribute("Version")!.Value);
            string candidatePath = Path.Combine(hostDirectory, id + ".dll");
            if (!File.Exists(candidatePath))
            {
                candidatePath = ResolveSharedRuntimeAssembly(id, declaredFrameworks, installedRuntimes)
                    ?? throw new InvalidOperationException($"Neither the package nor its declared shared runtimes supply '{id}'.");
            }

            AssemblyName identity = AssemblyName.GetAssemblyName(candidatePath);
            if (!string.Equals(identity.Name, id, StringComparison.Ordinal)
                || identity.Version is null
                || identity.Version.Major != catalogVersion.Major
                || identity.Version.Minor != catalogVersion.Minor)
            {
                throw new InvalidOperationException($"Packaged '{id}' identity '{identity.FullName}' does not match catalog '{catalogVersion}'.");
            }

            closure.Add(new ExpectedExtension(id, identity.FullName, Path.GetFullPath(candidatePath)));
        }

        return closure;
    }

    private static List<(string Name, Version RequiredVersion)> ReadDeclaredFrameworks(string runtimeConfigJson)
    {
        using JsonDocument document = JsonDocument.Parse(runtimeConfigJson);
        JsonElement runtimeOptions = document.RootElement.GetProperty("runtimeOptions");
        List<(string Name, Version RequiredVersion)> frameworks = [];
        if (runtimeOptions.TryGetProperty("frameworks", out JsonElement list) && list.ValueKind == JsonValueKind.Array)
        {
            foreach (JsonElement framework in list.EnumerateArray())
            {
                frameworks.Add((framework.GetProperty("name").GetString()!, Version.Parse(framework.GetProperty("version").GetString()!)));
            }
        }
        else if (runtimeOptions.TryGetProperty("framework", out JsonElement single) && single.ValueKind == JsonValueKind.Object)
        {
            frameworks.Add((single.GetProperty("name").GetString()!, Version.Parse(single.GetProperty("version").GetString()!)));
        }

        return frameworks;
    }

    private static async Task<IReadOnlyList<InstalledRuntime>> ListInstalledRuntimesAsync(string repositoryRoot, CancellationToken cancellationToken)
    {
        CompositionProcessResult list = await CompositionProcess.RunAsync(
            CompositionProcess.CreateStartInfo("dotnet", ["--list-runtimes"], repositoryRoot, null),
            TimeSpan.FromSeconds(30),
            cancellationToken).ConfigureAwait(true);
        list.ExitCode.ShouldBe(0, list.Output + Environment.NewLine + list.ErrorOutput);

        List<InstalledRuntime> runtimes = [];
        foreach (string line in list.Output.Split(['\r', '\n'], StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries))
        {
            Match match = RuntimeLinePattern().Match(line);
            if (match.Success && Version.TryParse(match.Groups[2].Value, out Version? installed))
            {
                runtimes.Add(new InstalledRuntime(match.Groups[1].Value, installed, match.Groups[3].Value));
            }
        }

        return runtimes;
    }

    private static string? ResolveSharedRuntimeAssembly(
        string assemblyId,
        IReadOnlyList<(string Name, Version RequiredVersion)> declaredFrameworks,
        IReadOnlyList<InstalledRuntime> installedRuntimes)
    {
        List<(Version Version, string Path)> candidates = [];
        foreach ((string name, Version required) in declaredFrameworks)
        {
            foreach (InstalledRuntime runtime in installedRuntimes)
            {
                if (!string.Equals(runtime.Name, name, StringComparison.Ordinal)
                    || runtime.Version.Major != required.Major
                    || runtime.Version.Minor != required.Minor
                    || runtime.Version < required)
                {
                    continue;
                }

                string candidate = Path.Combine(runtime.Directory, runtime.Version.ToString(), assemblyId + ".dll");
                if (File.Exists(candidate))
                {
                    candidates.Add((runtime.Version, candidate));
                }
            }
        }

        return candidates.OrderByDescending(candidate => candidate.Version).Select(candidate => candidate.Path).FirstOrDefault();
    }

    private static async Task<CompositionProcessResult> InvokeValidatePlatformAsync(
        string hostDirectory,
        string modelAssemblyPath,
        string workspace,
        CancellationToken cancellationToken)
    {
        _ = Directory.CreateDirectory(workspace);
        string declarationPath = Path.Combine(workspace, "declaration.json");
        await File.WriteAllTextAsync(declarationPath, "{}", cancellationToken).ConfigureAwait(true);

        string planPath = Path.Combine(workspace, "plan.json");
        var plan = new
        {
            schema = "hexalith.g4-run-plan.v1",
            runId = _validationRunId,
            tenantNamespace = "loader-fixture",
            foreignTenantNamespace = "loader-foreign",
            resourceNamespace = "loader-fixture",
            workspace,
            daprHome = workspace,
            readinessPath = Path.Combine(workspace, "readiness.json"),
            daprConfigPath = string.Empty,
            stateStoreComponentPath = string.Empty,
            pubSubComponentPath = string.Empty,
            isolatedResourcesPath = workspace,
            redisImage = string.Empty,
            ports = new { },
            modules = Array.Empty<object>(),
            uiMarkers = Array.Empty<object>(),
            platformDeclarationPaths = new[] { declarationPath },
            platformDeclarationHash = ComputeSha256Hex(declarationPath),
            platformModelAssemblyPath = modelAssemblyPath,
        };
        await File.WriteAllTextAsync(
            planPath,
            JsonSerializer.Serialize(plan, _indentedJsonOptions),
            cancellationToken).ConfigureAwait(true);

        string hostAssembly = Path.Combine(hostDirectory, "Hexalith.Builds.Module.AppHost.dll");
        Dictionary<string, string> environment = new(StringComparer.Ordinal)
        {
            ["HEXALITH_G4_PLAN"] = planPath,
            ["HEXALITH_G4_RUN_ID"] = _validationRunId,
            ["HEXALITH_G4_SIGNING_KEY"] = "synthetic-loader-fixture-only",
        };
        ProcessStartInfo start = CompositionProcess.CreateStartInfo(
            "dotnet",
            ["exec", hostAssembly, "--validate-platform"],
            hostDirectory,
            environment);
        return await CompositionProcess.RunAsync(start, TimeSpan.FromMinutes(1), cancellationToken).ConfigureAwait(true);
    }

    private static void RemoveSharedFrameworkDeclaration(string runtimeConfigPath, string frameworkName)
    {
        JsonNode root = JsonNode.Parse(File.ReadAllText(runtimeConfigPath))!;
        JsonArray frameworks = root["runtimeOptions"]!["frameworks"]!.AsArray();
        int removed = 0;
        for (int index = frameworks.Count - 1; index >= 0; index--)
        {
            if (string.Equals(frameworks[index]?["name"]?.GetValue<string>(), frameworkName, StringComparison.Ordinal))
            {
                frameworks.RemoveAt(index);
                removed++;
            }
        }

        removed.ShouldBe(1, $"Expected '{runtimeConfigPath}' to declare '{frameworkName}'.");
        File.WriteAllText(runtimeConfigPath, root.ToJsonString(_indentedJsonOptions));
    }

    private static void CopyDirectory(string sourceDirectory, string destinationDirectory)
    {
        _ = Directory.CreateDirectory(destinationDirectory);
        foreach (string directory in Directory.EnumerateDirectories(sourceDirectory, "*", SearchOption.AllDirectories))
        {
            _ = Directory.CreateDirectory(Path.Combine(destinationDirectory, Path.GetRelativePath(sourceDirectory, directory)));
        }

        foreach (string file in Directory.EnumerateFiles(sourceDirectory, "*", SearchOption.AllDirectories))
        {
            string destination = Path.Combine(destinationDirectory, Path.GetRelativePath(sourceDirectory, file));
            File.Copy(file, destination);
        }
    }

    private static string ComputeSha256Hex(string path) => Convert.ToHexString(SHA256.HashData(File.ReadAllBytes(path)));

    /// <summary>
    /// Packs the real CLI tool once per test class into an isolated scratch directory and deletes it on disposal.
    /// </summary>
    public sealed class PackagedCliFixture : IAsyncLifetime
    {
        private string? _scratch;

        /// <summary>Gets the repository root path.</summary>
        public string RepositoryRoot { get; private set; } = string.Empty;

        /// <summary>Gets the extracted CLI tool payload directory.</summary>
        public string PayloadDirectory { get; private set; } = string.Empty;

        /// <summary>Gets the extracted packaged <c>g4-host</c> directory.</summary>
        public string HostDirectory { get; private set; } = string.Empty;

        /// <summary>Gets the root packaged <c>Hexalith.Builds.Tooling.dll</c> path.</summary>
        public string RootToolingPath { get; private set; } = string.Empty;

        /// <summary>Gets the packaged <c>g4-host/Hexalith.Builds.Tooling.dll</c> path.</summary>
        public string HostToolingPath { get; private set; } = string.Empty;

        /// <summary>Gets the compiled offline platform-loader model assembly path.</summary>
        public string ModelAssemblyPath { get; private set; } = string.Empty;

        /// <inheritdoc/>
        public async ValueTask InitializeAsync()
        {
            _scratch = CompositionTestFiles.CreateDirectory();
            try
            {
                PackagedFixture prepared = await PreparePackagedFixtureAsync(_scratch, CancellationToken.None).ConfigureAwait(true);
                RepositoryRoot = prepared.RepositoryRoot;
                PayloadDirectory = prepared.PayloadDirectory;
                HostDirectory = prepared.HostDirectory;
                RootToolingPath = prepared.RootToolingPath;
                HostToolingPath = prepared.HostToolingPath;
                ModelAssemblyPath = prepared.ModelAssemblyPath;
            }
            catch
            {
                await DisposeAsync().ConfigureAwait(true);
                throw;
            }
        }

        /// <inheritdoc/>
        public ValueTask DisposeAsync()
        {
            if (_scratch is not null)
            {
                CompositionTestFiles.Delete(_scratch);
                _scratch = null;
            }

            return ValueTask.CompletedTask;
        }
    }

    private sealed record ExpectedExtension(string Name, string Identity, string Path);

    private sealed record InstalledRuntime(string Name, Version Version, string Directory);

    private sealed record PackagedFixture(
        string RepositoryRoot,
        string PayloadDirectory,
        string HostDirectory,
        string HostAssemblyPath,
        string RootToolingPath,
        string HostToolingPath,
        string ModelAssemblyPath);
}
