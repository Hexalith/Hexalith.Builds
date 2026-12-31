// <copyright file="CandidateArtifactTests.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.ModuleTool.Tests;

using System.Security.Cryptography;
using System.Text.Json;

using Hexalith.Builds.Tooling.CandidatePolicy;
using Hexalith.Builds.Tooling.Runtime;
using Hexalith.Builds.Tooling.TestReports;
using Hexalith.Builds.Tooling.Workspace;

using Shouldly;

using Xunit;

/// <summary>Exercises the real SDK, NuGet boundary and managed assembly loader without granting CI credit.</summary>
public sealed class CandidateArtifactTests
{
    /// <summary>Exercises the candidate service and tool entrypoints and both host package kinds.</summary>
    /// <returns>The measured live entry assemblies.</returns>
    [Fact]
    public async Task MapsServicesAndToolsAndPacksHostLibrariesAsync()
    {
        using PlatformManifestTestWorkspace temp = new();
        string root = Path.Combine(temp.Root, "owner");
        string workspace = Path.Combine(temp.Root, "run");
        const string owner = "Hexalith.McpCli";
        const string version = "1.0.0";
        CancellationToken token = TestContext.Current.CancellationToken;
        List<CandidateArtifact> inventory = [];
        const string service = owner + ".Service";
        const string suite = owner + ".Suite";
        foreach ((string id, string kind, string entry, string consumer) in new[]
        {
            (owner, "tool", owner, "mcpcli"),
            (service, "service", service, "composed-host"),
            (suite, "test", suite, "tests"),
            (owner + ".Server", "server", service, "composed-host"),
            (owner + ".Extension", "extension", service, "composed-host"),
        })
        {
            string project = "src/" + id + "/" + id + ".csproj";
            string folder = Path.GetDirectoryName(Path.Combine(root, project))!;
            _ = Directory.CreateDirectory(folder);
            string type = id == entry ? "Exe" : "Library";
            string dependency = id == service ? """<ItemGroup><PackageReference Include="Hexalith.McpCli.Server" Version="1.0.0" /><PackageReference Include="Hexalith.McpCli.Extension" Version="1.0.0" /></ItemGroup>""" : string.Empty;
            await File.WriteAllTextAsync(Path.Combine(root, project), $"""<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net11.0</TargetFramework><RepositoryType>git</RepositoryType><OutputType>{type}</OutputType></PropertyGroup>{dependency}</Project>""", token).ConfigureAwait(true);
            if (id == entry)
            {
                string code = id == service ? "foreach (string name in args) System.Reflection.Assembly.Load(name);" : "System.Console.WriteLine(123);";
                await File.WriteAllTextAsync(Path.Combine(folder, "Program.cs"), code, token).ConfigureAwait(true);
            }

            inventory.Add(new(id, kind, version, new Dictionary<string, string>(StringComparer.Ordinal) { [entry] = consumer }, project, null));
        }

        _ = await GitAsync("init", "--quiet").ConfigureAwait(true);
        _ = await GitAsync("add", ".").ConfigureAwait(true);
        _ = await GitAsync("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "test: create entry fixtures").ConfigureAwait(true);
        string revision = await GitAsync("rev-parse", "HEAD").ConfigureAwait(true);
        CandidateArtifactMap map = new(Path.Combine(workspace, "candidate"), owner, inventory);
        CandidatePolicyBinding authority = new("run", "attempt", 1, JsonSerializer.SerializeToElement(new { repository = "Hexalith/" + owner, moduleId = "mcpcli", committedRevision = revision }), default, default) { Artifacts = inventory };
        SourceMapping mapping = new(WorkspaceMode.Package, root, owner, [new(owner, "source", root)], true) { Candidate = map };
        await SourceMappingMaterializer.WriteAsync(mapping, workspace, token).ConfigureAwait(true);
        JsonElement expected = await CandidateRelease.PrepareAsync(authority, mapping, inventory.ToDictionary(a => a.Id, a => a.Version, StringComparer.Ordinal), workspace, token).ConfigureAwait(true);

        string retry = Path.Combine(temp.Root, "retry");
        CandidateArtifactMap repeated = new(Path.Combine(retry, "candidate"), owner, inventory);
        SourceMapping fresh = mapping with { Candidate = repeated };
        await SourceMappingMaterializer.WriteAsync(fresh, retry, token).ConfigureAwait(true);
        CandidatePolicyBinding second = authority with { RunId = "another", AttemptId = "retry", AttemptSequence = 2 };
        JsonElement actual = await CandidateRelease.PrepareAsync(second, fresh, inventory.ToDictionary(a => a.Id, a => a.Version, StringComparer.Ordinal), retry, token).ConfigureAwait(true);
        JsonElement.DeepEquals(expected, actual).ShouldBeTrue();
        repeated.Archives.ShouldBe(map.Archives);
        foreach (string id in new[] { service, suite })
        {
            foreach (string extension in new[] { ".runtimeconfig.json", ".deps.json" })
            {
                string relative = Path.GetRelativePath(map.DirectoryPath, Path.ChangeExtension(Entry(id), extension));
                byte[] first = await File.ReadAllBytesAsync(Path.Combine(map.DirectoryPath, relative), token).ConfigureAwait(true);
                byte[] next = await File.ReadAllBytesAsync(Path.Combine(repeated.DirectoryPath, relative), token).ConfigureAwait(true);
                next.ShouldBe(first);
            }
        }

        CandidateLoadObserver observer = new(map);
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable listener = observer.ConfigureAwait(true);
        JsonElement before = map.Observe(expected);
        IReadOnlyDictionary<string, string> environment = SourceMappingMaterializer.Environment(mapping, workspace);
        environment["HEXALITH_CANDIDATE_SERVICES"].ShouldBe(inventory[1].Project);
        (await PlatformManifestCommand.BuildMcpCliAsync(mapping, workspace, DateTimeOffset.UtcNow.AddMinutes(1), true, token).ConfigureAwait(true)).ShouldBe(Entry(owner));
        string selected = NativeTestExecutor.CandidateTestEntry(map, inventory[2].Project!, expected, token);
        selected.ShouldBe(Entry(suite));
        Should.Throw<CandidatePolicyException>(() => NativeTestExecutor.CandidateTestEntry(map, inventory[0].Project!, expected, token)).ArtifactId.ShouldBe(owner);
        foreach (string[] args in (string[][])[[Entry(service), owner + ".Server", owner + ".Extension"], [selected]])
        {
            CompositionProcessResult result = await CompositionProcess.RunAsync(CompositionProcess.CreateStartInfo("dotnet", args, workspace, environment), TimeSpan.FromMinutes(1), token).ConfigureAwait(true);
            result.ExitCode.ShouldBe(0, result.Output + result.ErrorOutput);
        }

        JsonElement after = map.Observe(expected);
        CandidatePolicyValidator.ValidateArtifacts(authority, before, after);
        after.GetProperty("loaded").GetProperty("items").GetArrayLength().ShouldBe(5);

        await InspectLiveReportAsync(map, workspace, owner, token).ConfigureAwait(true);

        string Entry(string id) => Path.Combine(map.DirectoryPath, "release", "bin", id, "release", id + ".dll");

        async Task<string> GitAsync(params string[] args)
        {
            CompositionProcessResult git = await GitWorkspaceProcess.RunAsync(root, token, args).ConfigureAwait(false);
            git.ExitCode.ShouldBe(0, git.ErrorOutput);
            return git.Output.Trim();
        }
    }

    /// <summary>A committed Release package must reach every consumer at its measured hash.</summary>
    /// <returns>Real build, restore and load observations.</returns>
    [Fact]
    public async Task ReleasePackageIsObservedInEachConsumerAsync()
    {
        using PlatformManifestTestWorkspace temp = new();
        string root = Path.Combine(temp.Root, "owner");
        string workspace = Path.Combine(temp.Root, "run");
        const string owner = "Hexalith.Orders";
        const string id = owner + ".Contracts";
        const string project = "src/" + id + "/" + id + ".csproj";
        const string version = "1.0.0";
        CancellationToken token = TestContext.Current.CancellationToken;
        string folder = Path.GetDirectoryName(Path.Combine(root, project))!;
        _ = Directory.CreateDirectory(folder);
        await File.WriteAllTextAsync(Path.Combine(root, project), """<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net11.0</TargetFramework><RepositoryType>git</RepositoryType></PropertyGroup></Project>""", token).ConfigureAwait(true);
        string source = Path.Combine(folder, "Example.cs");
        await File.WriteAllTextAsync(source, "public class Example { public static string Get() => \"committed\"; }", token).ConfigureAwait(true);
        await File.WriteAllTextAsync(Path.Combine(root, ".gitignore"), "ignored.cs", token).ConfigureAwait(true);
        _ = await GitAsync("init", "--quiet").ConfigureAwait(true);
        _ = await GitAsync("add", ".").ConfigureAwait(true);
        _ = await GitAsync("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "test: create release fixture").ConfigureAwait(true);
        string revision = await GitAsync("rev-parse", "HEAD").ConfigureAwait(true);
        Dictionary<string, string> consumers = new(StringComparer.Ordinal) { ["Gateway"] = "composed-host", ["Cli"] = "mcpcli", ["Suite"] = "tests" };
        CandidateArtifact artifact = new(id, "contracts", version, consumers, project, null);
        CandidateArtifactMap map = new(Path.Combine(workspace, "candidate"), owner, [artifact]);
        CandidatePolicyBinding authority = new("run", "attempt", 1, JsonSerializer.SerializeToElement(new { repository = "Hexalith/" + owner, moduleId = "orders", committedRevision = revision }), default, default) { Artifacts = map.Artifacts };
        SourceMapping mapping = new(WorkspaceMode.Package, root, owner, [new(owner, "source", root)], true) { Candidate = map };
        Dictionary<string, string> pins = new(StringComparer.Ordinal) { [id] = version };
        await SourceMappingMaterializer.WriteAsync(mapping, workspace, token).ConfigureAwait(true);
        JsonElement expected = await CandidateRelease.PrepareAsync(authority, mapping, pins, workspace, token).ConfigureAwait(true);
        CandidateLoadObserver observer = new(map);
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable listener = observer.ConfigureAwait(true);
        JsonElement before = map.Observe(expected);
        before.GetProperty("loaded").GetProperty("state").GetString().ShouldBe("not-yet-populated");
        string assembly = Path.Combine(map.DirectoryPath, "release", "bin", id, "release", id + ".dll");
        string hash = "sha256:" + Convert.ToHexStringLower(SHA256.HashData(await File.ReadAllBytesAsync(assembly, token).ConfigureAwait(true)));
        expected.GetProperty("items")[0].GetProperty("contentIdentity").GetString().ShouldBe(hash);
        IReadOnlyDictionary<string, string> environment = SourceMappingMaterializer.Environment(mapping, workspace);
        CompositionRunPlan plan = CompositionTestFiles.CreatePlan(temp.Root) with { CandidateExpected = expected, CandidatePolicy = authority, SourceMapping = mapping };
        using System.Diagnostics.Process host = new();
        ModuleTestSelection first = new("orders", "first", PersistedProfileNativeTests.MicrosoftTestingPlatform, "first.csproj", "manifest", "entry", 30, 30, default, default, default, "package");
        ModuleTestSelection last = first with { Name = "last" };
        CompositionRunSession session = new(plan with { SelectedTest = first, SelectedTests = [first, last] }, new(CompositionReadiness.SupportedSchema, plan.RunId, new Uri("http://127.0.0.1:20012/"), null, []), "offline-only", host)
        {
            EnvironmentBindings = JsonSerializer.SerializeToElement(new { artifacts = before }),
        };
        foreach (string consumer in consumers.Keys)
        {
            string path = Path.Combine(workspace, consumer);
            _ = Directory.CreateDirectory(path);
            await File.WriteAllTextAsync(Path.Combine(path, consumer + ".csproj"), """<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net11.0</TargetFramework><OutputType>Exe</OutputType></PropertyGroup><ItemGroup><PackageReference Include="Hexalith.Orders.Contracts" Version="1.0.0" /></ItemGroup></Project>""", token).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(path, "Program.cs"), "System.Console.WriteLine(Example.Get());", token).ConfigureAwait(true);
            CompositionProcessResult result = await CompositionProcess.RunAsync(CompositionProcess.CreateStartInfo("dotnet", ["run", "-c", "Release", "--disable-build-servers"], path, environment), TimeSpan.FromMinutes(1), token).ConfigureAwait(true);
            result.ExitCode.ShouldBe(0, result.Output + result.ErrorOutput);
            result.Output.ShouldContain("committed");
            if (consumer == "Cli")
            {
                map.Complete(session);
                session.EnvironmentBindings.Value.GetProperty("artifacts").GetProperty("loaded").GetProperty("items").GetArrayLength().ShouldBe(2);
                session.Plan = session.Plan with { SelectedTest = last };
                Should.Throw<CandidatePolicyException>(() => map.Complete(session)).ArtifactId.ShouldBe(id);
            }
        }

        JsonElement observed = map.Observe(expected);
        CandidatePolicyValidator.ValidateArtifacts(authority, before, observed);
        observed.GetProperty("loaded").GetProperty("items").GetArrayLength().ShouldBe(3);
        await File.WriteAllTextAsync(Path.Combine(map.DirectoryPath, id + "+Gateway+" + new string('0', 64) + ".load"), string.Empty, token).ConfigureAwait(true);
        map.Observe(expected).GetProperty("loaded").GetProperty("items").GetArrayLength().ShouldBe(3);
        JsonElement substituted = JsonSerializer.SerializeToElement(new { items = new[] { new { artifactId = id, contentIdentity = "sha256:" + new string('0', 64) } } });
        Should.Throw<CandidatePolicyException>(() => map.Observe(substituted)).ArtifactId.ShouldBe(id);
        map.Complete(session);
        JsonElement.DeepEquals(session.EnvironmentBindings.Value.GetProperty("artifacts"), observed).ShouldBeTrue();
        string lower = id.ToLowerInvariant();
        await File.AppendAllTextAsync(Path.Combine(map.Cache, lower, version, lower + "." + version + ".nupkg"), "substitution", token).ConfigureAwait(true);
        CompositionProcessResult rebuild = await CompositionProcess.RunAsync(
            CompositionProcess.CreateStartInfo("dotnet", ["build", "--no-restore", "-c", "Release", "--disable-build-servers", "-t:Rebuild"], Path.Combine(workspace, "Gateway"), environment),
            TimeSpan.FromMinutes(1),
            token).ConfigureAwait(true);
        rebuild.ExitCode.ShouldNotBe(0);
        (rebuild.Output + rebuild.ErrorOutput).ShouldContain("HXW005");
        (rebuild.Output + rebuild.ErrorOutput).ShouldContain(id);

        await File.WriteAllTextAsync(Path.Combine(root, "ignored.cs"), "uncommitted", token).ConfigureAwait(true);
        string next = Path.Combine(temp.Root, "retry");
        SourceMapping retry = mapping with { Candidate = map with { DirectoryPath = Path.Combine(next, "candidate") } };
        CandidatePolicyException refusal = await Should.ThrowAsync<CandidatePolicyException>(() => CandidateRelease.PrepareAsync(authority, retry, pins, next, token)).ConfigureAwait(true);
        refusal.ArtifactId.ShouldBe(id);
        refusal.Condition.ShouldBe("clean-exact-candidate-checkout-required");

        async Task<string> GitAsync(params string[] args)
        {
            CompositionProcessResult git = await GitWorkspaceProcess.RunAsync(root, token, args).ConfigureAwait(false);
            git.ExitCode.ShouldBe(0, git.ErrorOutput);
            return git.Output.Trim();
        }
    }

    private static async Task InspectLiveReportAsync(CandidateArtifactMap original, string workspace, string owner, CancellationToken token)
    {
        const string suite = "Smoke.Tests";
        const string project = "tests/Smoke.Tests.csproj";
        string root = Path.Combine(workspace, "source");
        string tests = Path.Combine(root, "tests");
        _ = Directory.CreateDirectory(tests);
        string destination = Path.Combine(original.DirectoryPath, "release", "bin", suite, "release");
        string selected = Path.Combine(destination, suite + ".dll");
        string packages = CompositionAspireHostPaths.DefaultPackagesRoot();
        const string definition = """
            <Project Sdk="Microsoft.NET.Sdk">
              <PropertyGroup>
                <TargetFramework>net11.0</TargetFramework>
                <OutputType>Exe</OutputType>
                <IsTestProject>true</IsTestProject>
                <UseMicrosoftTestingPlatformRunner>true</UseMicrosoftTestingPlatformRunner>
              </PropertyGroup>
              <ItemGroup><PackageReference Include="xunit.v3" Version="4.0.4" /></ItemGroup>
            </Project>
            """;
        await File.WriteAllTextAsync(Path.Combine(root, project), definition, token).ConfigureAwait(true);
        await File.WriteAllTextAsync(Path.Combine(tests, "Suite.cs"), "namespace Smoke; public sealed class Suite { [Xunit.Fact] public void Works() => Xunit.Assert.True(System.Environment.ProcessId > 0); }", token).ConfigureAwait(true);
        CompositionProcessResult build = await CompositionProcess.RunAsync(CompositionProcess.CreateStartInfo("dotnet", ["build", "--disable-build-servers", "-c", "Release", "--artifacts-path", Path.Combine(original.DirectoryPath, "release"), "-p:RestoreSources=" + packages], tests, null), TimeSpan.FromMinutes(1), token).ConfigureAwait(true);
        build.ExitCode.ShouldBe(0, build.Output + build.ErrorOutput);
        CandidateArtifact artifact = new(suite, "test", "1.0.0", new Dictionary<string, string>(StringComparer.Ordinal) { [suite] = "tests" }, project, null);
        CandidateArtifactMap map = original with { Pipe = Guid.NewGuid().ToString("N"), CaptureEntries = true, Artifacts = [.. original.Artifacts, artifact] };
        CandidateLoadObserver observer = new(map);
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable listener = observer.ConfigureAwait(true);
        Dictionary<string, string> environment = [with(StringComparer.Ordinal)];
        map.Apply(environment);
        string model = owner + ".Service";
        string host = Path.Combine(map.DirectoryPath, "release", "bin", model, "release", model + ".dll");
        observer.Preflight = true;
        CompositionProcessResult preflight = await CompositionProcess.RunAsync(CompositionProcess.CreateStartInfo("dotnet", ["exec", host], workspace, environment), TimeSpan.FromMinutes(1), token).ConfigureAwait(true);
        preflight.ExitCode.ShouldBe(0, preflight.ErrorOutput);
        observer.Preflight = false;
        observer.Loads.ShouldBeEmpty();
        Should.Throw<CandidatePolicyException>(() => observer.VerifyHost(preflight.ProcessId, model)).ArtifactId.ShouldBe(model);
        CompositionProcessResult modelRun = await CompositionProcess.RunAsync(CompositionProcess.CreateStartInfo("dotnet", ["exec", host], workspace, environment), TimeSpan.FromMinutes(1), token).ConfigureAwait(true);
        modelRun.ExitCode.ShouldBe(0, modelRun.ErrorOutput);
        observer.VerifyHost(modelRun.ProcessId, model);
        string cli = Path.Combine(workspace, "tools", "mcpcli", "bin", owner, "release");
        _ = Directory.CreateDirectory(cli);
        foreach (string file in Directory.EnumerateFiles(Path.Combine(map.DirectoryPath, "release", "bin", owner, "release")))
        {
            File.Copy(file, Path.Combine(cli, Path.GetFileName(file)));
        }

        CompositionProcessResult client = await CompositionProcess.RunAsync(CompositionProcess.CreateStartInfo("dotnet", [Path.Combine(cli, owner + ".dll"), "modules", "--strict"], workspace, environment), TimeSpan.FromMinutes(1), token).ConfigureAwait(true);
        client.ExitCode.ShouldBe(0, client.ErrorOutput);
        string directory = Path.Combine(workspace, "native-tests");
        _ = Directory.CreateDirectory(directory);
        string report = Path.Combine(directory, "native.trx");
        environment["HEXALITH_CANDIDATE_INSPECT_REPORT"] = suite;
        IReadOnlyList<string> args = NativeTestExecutor.CreatePreparedArguments("mtp", selected, directory);
        string manifest = Path.Combine(root, "manifest.json");
        await File.WriteAllTextAsync(manifest, "{}", token).ConfigureAwait(true);
        ModuleTestSelection selection = new("smoke", "verify", "mtp", project, Hash(manifest), Hash(Path.Combine(root, project)), 30, 30, default, default, default, "package");
        JsonElement profile = JsonSerializer.SerializeToElement(new { name = "verify", entry = project, executor = "mtp", mode = "package", executionTimeoutSeconds = 30, stopTimeoutSeconds = 30, reportFormat = "trx" });
        string hash = "sha256:" + Hash(selected);
        CandidateSuiteEnrollment enrollment = new(
            profile,
            JsonSerializer.SerializeToElement(new { selector = "all" }),
            selection.ManifestHash,
            selection.EntryHash,
            Hash(Path.ChangeExtension(selected, "runtimeconfig.json")),
            Hash(Path.ChangeExtension(selected, "deps.json")),
            new Dictionary<string, string>(StringComparer.Ordinal) { ["tests/Suite.cs"] = Hash(Path.Combine(tests, "Suite.cs")) },
            ["Smoke.Suite.Works"],
            new Dictionary<string, string>(StringComparer.Ordinal),
            new Dictionary<string, string>(StringComparer.Ordinal) { [suite] = hash },
            new Dictionary<string, JsonElement>(StringComparer.Ordinal));
        CompositionRunPlan plan = CompositionTestFiles.CreatePlan(root) with
        {
            Workspace = workspace,
            PlatformDeclarationPaths = [manifest],
            CandidatePolicy = new("run", "attempt", 1, default, default, default) { Suite = enrollment },
            CandidateExpected = JsonSerializer.SerializeToElement(new { items = new[] { new { artifactId = suite, contentIdentity = hash } } }),
            SelectedTest = selection,
            SourceMapping = new(WorkspaceMode.Package, root, owner, [], true) { Candidate = map },
        };
        JsonElement declaration = CandidateSuite.Measure(plan, null, token);
        CandidateSuiteEnrollment substituted = enrollment with { EntryIdentities = new Dictionary<string, string>(StringComparer.Ordinal) { [suite] = "sha256:" + new string('0', 64) } };
        CompositionRunPlan foreign = plan with { CandidatePolicy = plan.CandidatePolicy with { Suite = substituted } };
        Should.Throw<CandidatePolicyException>(() => CandidateSuite.Measure(foreign, null, token)).ArtifactId.ShouldBe(suite);
        CompositionProcessResult test = await CompositionProcess.RunAsync(CompositionProcess.CreateStartInfo("dotnet", args, workspace, environment), TimeSpan.FromMinutes(1), token).ConfigureAwait(true);
        test.ExitCode.ShouldBe(0, test.Output + test.ErrorOutput);
        JsonElement.DeepEquals(declaration, CandidateSuite.Measure(plan, observer.Invocation, token)).ShouldBeTrue();
        Should.Throw<CandidatePolicyException>(() => CandidateSuite.Measure(plan, ["dotnet", selected, "--filter", "Works"], token)).Condition.ShouldBe("candidate-invocation-mismatch");
        await File.WriteAllTextAsync(Path.Combine(tests, "Extra.cs"), "// extra", token).ConfigureAwait(true);
        Should.Throw<CandidatePolicyException>(() => CandidateSuite.Measure(plan, null, token)).Condition.ShouldBe("candidate-suite-source-mismatch");
        observer.Invocation.ShouldBe(["dotnet", .. args]);
        _ = observer.ReportDigest.ShouldNotBeNull();
        Should.Throw<CandidatePolicyException>(() => observer.Entries(test.ProcessId, suite)).ArtifactId.ShouldBe(owner);
        observer.ClientPid = client.ProcessId;
        observer.Entries(test.ProcessId, suite).Count.ShouldBe(3);
        Should.Throw<CandidatePolicyException>(() => observer.Entries(client.ProcessId, suite)).ArtifactId.ShouldBe(suite);
        string raw = await File.ReadAllTextAsync(report, token).ConfigureAwait(true);
        (NativeTestReportLoadResult inspected, _) = await SelectedNativeTestReport.ReadAsync(report, workspace, [], token, selected, ["Smoke.Suite.Works"], observer.ReportDigest).ConfigureAwait(true);
        inspected.Outcomes.ShouldNotBeNull()["Smoke.Suite.Works"].ShouldBe("passed");
        inspected.IsValid.ShouldBeTrue();
        File.Exists(report).ShouldBeFalse();
        await File.WriteAllTextAsync(report, raw + " ", token).ConfigureAwait(true);
        (NativeTestReportLoadResult replacement, byte[]? bytes) = await SelectedNativeTestReport.ReadAsync(report, workspace, [], token, selected, ["Smoke.Suite.Works"], observer.ReportDigest).ConfigureAwait(true);
        replacement.IsValid.ShouldBeFalse();
        bytes.ShouldBeNull();
        map.MeasureArchives(enrollment, token).Count.ShouldBe(2);
        CandidateArtifact package = map.Artifacts.First(item => item.Kind == "server");
        await File.AppendAllTextAsync(Path.Combine(map.Feed, package.Id + "." + package.Version + ".nupkg"), "changed", token).ConfigureAwait(true);
        Should.Throw<CandidatePolicyException>(() => map.MeasureArchives(enrollment, token)).ArtifactId.ShouldBe(package.Id);

        static string Hash(string path) => Convert.ToHexStringLower(SHA256.HashData(File.ReadAllBytes(path)));
    }
}