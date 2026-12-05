// <copyright file="DeclarationClosureTests.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.ModuleTool.Tests;

using System.Security.Cryptography;
using System.Text;
using System.Text.Json.Nodes;

using Aspire.Hosting;

using Hexalith.Builds.ModuleHosts.AppHost;
using Hexalith.Builds.ModuleTool.Tests.Workspace;
using Hexalith.Builds.Tooling.Manifest;
using Hexalith.Builds.Tooling.Runtime;
using Hexalith.Builds.Tooling.TestEnvironment;
using Hexalith.Builds.Tooling.Workspace;

using Shouldly;

using Xunit;

/// <summary>Proves source dependency selection and the shared release provenance refusals.</summary>
public sealed class DeclarationClosureTests
{
    /// <summary>Selects each owner once and finds Conversations through Projects using the canonical Platform declaration.</summary>
    [Fact]
    public void VerifiedSelectorSelectsEveryOwnerOnce()
    {
        using PlatformManifestTestWorkspace workspace = new();
        CompositionDeclarationOptions options = CompleteEnvironmentFixture.CreateSourceOptions(workspace.Root);
        IReadOnlyList<PlatformModuleDeclaration> closure = CompositionDeclarationClosure.Load(options);

        closure.Select(declaration => CompositionDeclarationClosure.Id(declaration.Declaration)).Order(StringComparer.Ordinal)
            .ShouldBe(CompleteEnvironmentFixture.SelectedOwners);
        Path.GetFullPath(closure.Single(declaration => CompositionDeclarationClosure.Id(declaration.Declaration) == "platform").Source).ShouldBe(options.DeclarationPaths.Single());
        closure.Single(declaration => CompositionDeclarationClosure.Id(declaration.Declaration) == "mcpcli")
            .Declaration.GetProperty("identity").GetProperty("servers").GetArrayLength().ShouldBe(0);
    }

    /// <summary>Refuses a changed transitive declaration at the real AppHost plan-validation boundary.</summary>
    [Fact]
    public void CompleteAppHostRequiresTheCoordinatedDeclarationClosure()
    {
        using PlatformManifestTestWorkspace workspace = new();
        CompositionDeclarationOptions options = CompleteEnvironmentFixture.CreateSourceOptions(workspace.Root);
        string selector = options.DeclarationPaths.Single();
        IReadOnlyList<PlatformModuleDeclaration> closure = CompositionDeclarationClosure.Load(options);
        CompositionRunPlan plan = CompositionTestFiles.CreatePlan(workspace.Root) with
        {
            PlatformDeclarationPaths = [selector],
            PlatformActiveModule = "platform",
            PlatformModelAssemblyPath = Path.Combine(workspace.Root, "missing-model.dll"),
            PlatformDeclarationHash = Convert.ToHexString(SHA256.HashData(File.ReadAllBytes(selector))),
            SourceMapping = options.Mapping,
            CompositionContentIdentity = TestEnvironmentDescriptorWriter.CompositionIdentity(closure, null),
        };

        IReadOnlyList<PlatformModuleDeclaration> verified = RunTopology.VerifyPlatformDeclaration(plan).ShouldNotBeNull();
        string transitiveOwner = closure.Single(declaration => CompositionDeclarationClosure.Id(declaration.Declaration) == "conversations").Source;
        File.AppendAllText(transitiveOwner, " ");
        CompositionDeclarationOptions modelOptions = options with { DeclarationPaths = plan.PlatformDeclarationPaths, Workspace = plan.Workspace };
        CompositionDeclarationClosure.ComposeVerifiedModel(plan, verified, () =>
            CompositionDeclarationClosure.Load(modelOptions).ShouldBeSameAs(verified));
        CompositionDeclarationClosure.Load(modelOptions).ShouldNotBeSameAs(verified);

        IDistributedApplicationBuilder builder = DistributedApplication.CreateBuilder();
        Should.Throw<InvalidDataException>(() => RunTopology.Compose(builder, plan, "fixture-signing-key")).Message.ShouldContain("closure changed");
    }

    /// <summary>Refuses a missing owner, substituted owner identity, dependency cycle or selector outside the verified root.</summary>
    /// <param name="fault">The authority or dependency fault to inject.</param>
    /// <param name="diagnostic">The expected owner or root diagnostic.</param>
    [Theory]
    [InlineData("missing", "Hexalith.Conversations")]
    [InlineData("projects-dependency", "Hexalith.Projects")]
    [InlineData("wrong-owner", "Hexalith.Projects")]
    [InlineData("cycle", "dependency cycle")]
    [InlineData("wrong-path", "verified Platform root")]
    [InlineData("foreign-root", "verified Platform root")]
    [InlineData("unverified", "verified Platform root")]
    public void CompleteSelectorRefusesInvalidOwnerGraph(string fault, string diagnostic)
    {
        using PlatformManifestTestWorkspace workspace = new();
        CompositionDeclarationOptions options = CompleteEnvironmentFixture.CreateSourceOptions(workspace.Root);
        string projects = Path.Combine(workspace.Root, "references", "Hexalith.Projects");
        string conversations = Path.Combine(workspace.Root, "references", "Hexalith.Conversations");

        switch (fault)
        {
            case "missing":
                Directory.Delete(conversations, recursive: true);
                break;
            case "projects-dependency":
                _ = CompleteEnvironmentFixture.WriteManifest(projects, "projects", ["folders"]);
                break;
            case "wrong-owner":
                _ = CompleteEnvironmentFixture.WriteManifest(projects, "mcpcli", ["conversations"]);
                break;
            case "cycle":
                _ = CompleteEnvironmentFixture.WriteManifest(conversations, "conversations", ["projects"]);
                break;
            case "wrong-path":
                string foreign = Path.Combine(workspace.Root, "fake.json");
                File.Copy(options.DeclarationPaths.Single(), foreign);
                options = options with { DeclarationPaths = [foreign] };
                break;
            case "foreign-root":
                options = options with { Mapping = options.Mapping with { PlatformIdentity = options.Mapping.PlatformIdentity! with { IsPlatformRepository = false } } };
                break;
            default:
                options = options with { Mapping = options.Mapping with { IdentityFindings = [new PlatformIdentityFinding("HXW008", "Fixture identity drift.", workspace.Root)] } };
                break;
        }

        Should.Throw<InvalidDataException>(() => CompositionDeclarationClosure.Load(options)).Message.ShouldContain(diagnostic);
    }

    /// <summary>Discovers only declared, enrolled owners from canonical Projects source checkouts.</summary>
    /// <param name="fault">The declaration or mapping change to exercise.</param>
    /// <param name="diagnostic">The expected refusal, or null for a valid closure.</param>
    /// <returns>The closure assertions.</returns>
    /// <exception cref="ArgumentOutOfRangeException">The fixture fault is unknown.</exception>
    [Theory]
    [InlineData("none", null)]
    [InlineData("bom", null)]
    [InlineData("large", null)]
    [InlineData("source-warnings", null)]
    [InlineData("not-declared", null)]
    [InlineData("not-enrolled", "mcpcli: identity.dependencies: owner declaration is unavailable")]
    [InlineData("missing", "Hexalith.Parties")]
    [InlineData("unmapped", "Hexalith.Parties")]
    [InlineData("indirect", "Hexalith.Parties")]
    [InlineData("noncanonical-mapping", "Hexalith.Parties")]
    [InlineData("duplicate-extension", "eventstore-extension-duplicate")]
    [InlineData("wrong-owner", "must identify owner 'parties'")]
    [InlineData("cycle", "dependency cycle")]
    [InlineData("unverified", "aligned Platform identity")]
    [InlineData("platform-drift", "aligned Platform identity")]
    [InlineData("platform-staged-drift", "aligned Platform identity")]
    [InlineData("platform-identity-missing", "aligned Platform identity")]
    [InlineData("platform-identity-mismatch", "aligned Platform identity")]
    [InlineData("wrong-path", "parties: identity.dependencies: owner declaration is unavailable")]
    [InlineData("uncommitted", "committed canonical declaration")]
    public async Task ProjectsSourceClosureRequiresCommittedSelectorAndDirectOwnersAsync(string fault, string? diagnostic)
    {
        using PlatformManifestTestWorkspace workspace = new();
        string root = workspace.Root;
        string[] dependencies = fault switch
        {
            "not-declared" => ["folders", "parties"],
            "not-enrolled" => ["parties", "folders", "conversations", "mcpcli"],
            _ => ["parties", "folders", "conversations"],
        };
        CompositionDeclarationOptions options = await ProjectsSourceOptionsAsync(root, dependencies, fault).ConfigureAwait(true);
        SourceMapping mapping = options.Mapping;
        string manifest = options.DeclarationPaths.Single();
        string parties = Path.Combine(root, "references", "Hexalith.Parties");
        switch (fault)
        {
            case "not-declared":
                // An undeclared checkout must not be read, even if mapped and present.
                await File.WriteAllTextAsync(
                    Path.Combine(root, "references", "Hexalith.Conversations", "module", "hexalith.module-manifest.v2.json"),
                    "{",
                    TestContext.Current.CancellationToken).ConfigureAwait(true);
                break;
            case "missing":
                Directory.Delete(parties, recursive: true);
                break;
            case "unmapped":
                mapping = mapping with { Entries = [.. mapping.Entries.Where(entry => entry.Identity != "Hexalith.Parties")] };
                break;
            case "indirect":
                string nested = Path.Combine(root, "references", "Hexalith.Folders", "references");
                _ = Directory.CreateDirectory(nested);
                string nestedParties = Path.Combine(nested, "Hexalith.Parties");
                Directory.Move(parties, nestedParties);
                mapping = mapping with { Entries = [.. mapping.Entries.Select(entry => entry.Identity == "Hexalith.Parties" ? entry with { Path = nestedParties } : entry)] };
                break;
            case "noncanonical-mapping":
                string substitute = Path.Combine(root, "substituted-parties");
                _ = CompleteEnvironmentFixture.WriteManifest(substitute, "parties", ["eventstore", "tenants"]);
                mapping = mapping with { Entries = [.. mapping.Entries.Select(entry => entry.Identity == "Hexalith.Parties" ? entry with { Path = substitute } : entry)] };
                break;
            case "duplicate-extension":
                foreach (string repository in new[] { "Hexalith.Parties", "Hexalith.Folders" })
                {
                    string ownerPath = Path.Combine(root, "references", repository, "module", "hexalith.module-manifest.v2.json");
                    CancellationToken cancellationToken = TestContext.Current.CancellationToken;
                    JsonNode owner = JsonNode.Parse(await File.ReadAllTextAsync(ownerPath, cancellationToken).ConfigureAwait(true))!;
                    owner["modules"]![0]!["runtime"]!["eventStoreExtensions"] = JsonNode.Parse("""
                        [{"packageId":"Hexalith.Shared.EventStoreExtensions","extensionId":"shared","extensionApiMajor":1,"configurationInputs":[]}]
                        """);
                    await File.WriteAllTextAsync(ownerPath, owner.ToJsonString(), cancellationToken).ConfigureAwait(true);
                }

                break;
            case "wrong-owner":
                _ = CompleteEnvironmentFixture.WriteManifest(parties, "folders", []);
                break;
            case "cycle":
                _ = CompleteEnvironmentFixture.WriteManifest(parties, "parties", ["projects"]);
                break;
            case "unverified":
                mapping = mapping with { PlatformIdentity = null };
                break;
            case "platform-drift":
                mapping = mapping with { PlatformIdentity = mapping.PlatformIdentity! with { CheckoutCommit = new string('b', 40) } };
                break;
            case "platform-staged-drift":
                mapping = mapping with { PlatformIdentity = mapping.PlatformIdentity! with { CompositionCommit = new string('b', 40) } };
                break;
            case "platform-identity-missing":
            case "platform-identity-mismatch":
                mapping = mapping with { IdentityFindings = [new PlatformIdentityFinding(fault == "platform-identity-missing" ? "HXW007" : "HXW008", "Platform identity is unavailable or changed.", root)] };
                break;
            case "source-warnings":
                mapping = mapping with { IdentityFindings = [new PlatformIdentityFinding("HXW009", "Builds catalog differs.", root), new PlatformIdentityFinding("HXW011", "No release tag.", root)] };
                break;
            case "wrong-path":
                string alternative = Path.Combine(root, "other.json");
                File.Copy(manifest, alternative);
                manifest = alternative;
                break;
            case "uncommitted":
                await File.AppendAllTextAsync(manifest, " ", TestContext.Current.CancellationToken).ConfigureAwait(true);
                break;
            case "none":
            case "bom":
            case "large":
            case "not-enrolled":
                break;
            default:
                throw new ArgumentOutOfRangeException(nameof(fault));
        }

        options = options with { Mapping = mapping, DeclarationPaths = [manifest] };
        if (diagnostic is not null)
        {
            Should.Throw<InvalidDataException>(() => CompositionDeclarationClosure.Load(options)).Message.ShouldContain(diagnostic);
            return;
        }

        IReadOnlyList<PlatformModuleDeclaration> closure = CompositionDeclarationClosure.Load(options);
        closure.Select(declaration => CompositionDeclarationClosure.Id(declaration.Declaration)).Order(StringComparer.Ordinal).ShouldBe(fault == "not-declared"
            ? ["eventstore", "folders", "memories", "parties", "projects", "tenants"]
            : ["conversations", "eventstore", "folders", "memories", "parties", "projects", "tenants"]);
        closure.Single(declaration => CompositionDeclarationClosure.Id(declaration.Declaration) == "parties").FullPath
            .ShouldBe(Path.Combine(parties, "module", "hexalith.module-manifest.v2.json"));
    }

    /// <summary>Authenticates all additional Projects owners against the pinned consumer view without source fallbacks.</summary>
    /// <param name="owner">The release authority being changed, or null for a valid package closure.</param>
    /// <param name="fault">The owner evidence fault to inject.</param>
    /// <returns>The package closure assertions.</returns>
    [Theory]
    [InlineData(null, "none")]
    [InlineData("parties", "missing")]
    [InlineData("folders", "commit")]
    [InlineData("conversations", "manifest")]
    public async Task ProjectsPackageClosureRequiresCatalogSelectedReleaseEvidenceAsync(string? owner, string fault)
    {
        using WorkspaceGitFixture fixture = await CompleteEnvironmentFixture.CreateGitAsync().ConfigureAwait(true);
        (string _, Dictionary<string, string> commits, Dictionary<string, string> hashes) = await CompleteEnvironmentFixture.PopulateGitAsync(fixture, package: false).ConfigureAwait(true);
        string root = fixture.Checkout;
        string platform = Path.Combine(root, "references", "Hexalith.Platform");
        CancellationToken token = TestContext.Current.CancellationToken;
        string[] dependencies = ["conversations", "eventstore", "folders", "memories", "parties", "tenants"];
        string manifest = CompleteEnvironmentFixture.WriteManifest(root, "projects", dependencies);
        _ = await WorkspaceGitFixture.RunGitAsync(root, "add", Path.GetRelativePath(root, manifest)).ConfigureAwait(true);
        _ = await WorkspaceGitFixture.RunGitAsync(root, "-c", "user.name=Workspace Test", "-c", "user.email=workspace@example.invalid", "commit", "-m", "fixture Projects selector").ConfigureAwait(true);
        SourceMapping resolved = await WorkspaceRootResolver.ResolveAsync(manifest, WorkspaceMode.Package, token).ConfigureAwait(true);
        SourceMapping mapping = resolved with
        {
            ActiveModule = "Hexalith.Projects",
            Entries = [new SourceMappingEntry("Hexalith.Projects", "source", root)],
        };
        string relative = Path.Combine("src", "Hexalith.Platform.Composition", "Declarations");
        string snapshots = Path.Combine(platform, relative);
        _ = Directory.CreateDirectory(snapshots);
        foreach (string snapshot in Directory.EnumerateFiles(Path.Combine(fixture.Directory, "platform", relative)))
        {
            File.Copy(snapshot, Path.Combine(snapshots, Path.GetFileName(snapshot)));
        }

        CompositionDeclarationOptions options = new(mapping, [manifest])
        {
            ActiveModule = "projects",
            ReleaseCommits = commits,
            ReleaseSnapshotHashes = hashes,
        };
        if (owner is not null)
        {
            string key = owner + "/9.3.6";
            switch (fault)
            {
                case "missing":
                    File.Delete(Path.Combine(snapshots, owner + ".json"));
                    break;
                case "commit":
                    commits[key] = new string('b', 40);
                    break;
                default:
                    hashes[key] = new string('b', 64);
                    break;
            }

            InvalidDataException failure = await Should.ThrowAsync<InvalidDataException>(() =>
                CompositionDeclarationClosure.LoadForConsumerAsync(options, token)).ConfigureAwait(true);
            failure.Message.ShouldContain(CompositionDeclarationClosure.Repository(owner));
            return;
        }

        IReadOnlyList<PlatformModuleDeclaration> closure = await CompositionDeclarationClosure.LoadForConsumerAsync(options, token).ConfigureAwait(true);
        closure.Select(declaration => CompositionDeclarationClosure.Id(declaration.Declaration)).Order(StringComparer.Ordinal)
            .ShouldBe(dependencies.Append("projects").Order(StringComparer.Ordinal));
        closure.Where(declaration => CompositionDeclarationClosure.Id(declaration.Declaration) != "projects")
            .ShouldAllBe(declaration => declaration.Source.StartsWith(snapshots, StringComparison.Ordinal));
    }

    /// <summary>Verifies the Projects AppHost reuses the coordinated closure and refuses drift before composing.</summary>
    /// <returns>The AppHost closure assertions.</returns>
    [Fact]
    public async Task ProjectsAppHostRequiresTheCoordinatedSourceClosureAsync()
    {
        using PlatformManifestTestWorkspace workspace = new();
        CompositionDeclarationOptions options = await ProjectsSourceOptionsAsync(workspace.Root, ["parties", "folders", "conversations"]).ConfigureAwait(true);
        string manifest = options.DeclarationPaths.Single();
        CancellationToken token = TestContext.Current.CancellationToken;
        IReadOnlyList<PlatformModuleDeclaration> closure = CompositionDeclarationClosure.Load(options);
        CompositionRunPlan plan = CompositionTestFiles.CreatePlan(workspace.Root) with
        {
            PlatformDeclarationPaths = options.DeclarationPaths,
            PlatformActiveModule = "projects",
            PlatformModelAssemblyPath = Path.Combine(workspace.Root, "missing-model.dll"),
            PlatformDeclarationHash = Convert.ToHexString(SHA256.HashData(await File.ReadAllBytesAsync(manifest, token).ConfigureAwait(true))),
            SourceMapping = options.Mapping,
            CompositionContentIdentity = TestEnvironmentDescriptorWriter.CompositionIdentity(closure, null),
        };

        IReadOnlyList<PlatformModuleDeclaration> verified = RunTopology.VerifyPlatformDeclaration(plan).ShouldNotBeNull();
        string owner = closure.Single(declaration => CompositionDeclarationClosure.Id(declaration.Declaration) == "conversations").FullPath!;
        await File.AppendAllTextAsync(owner, " ", token).ConfigureAwait(true);
        CompositionDeclarationClosure.ComposeVerifiedModel(plan, verified, () =>
            CompositionDeclarationClosure.Load(options with { Workspace = plan.Workspace }).ShouldBeSameAs(verified));
        IDistributedApplicationBuilder builder = DistributedApplication.CreateBuilder();
        Should.Throw<InvalidDataException>(() => RunTopology.Compose(builder, plan, "fixture-signing-key")).Message.ShouldContain("Projects source declaration closure changed");

        RunTopology.VerifyPlatformDeclaration(plan with { SourceMapping = options.Mapping with { Mode = WorkspaceMode.Package } }).ShouldBeNull();
    }

    /// <summary>Refuses a matching owner identity whose Projects release metadata differs from the pinned catalog.</summary>
    /// <returns>The package refusal assertions.</returns>
    [Fact]
    public async Task CompletePackageSelectorRejectsMismatchedProjectsSnapshotAsync()
    {
        using WorkspaceGitFixture fixture = await CompleteEnvironmentFixture.CreateGitAsync().ConfigureAwait(true);
        (string manifest, Dictionary<string, string> commits, Dictionary<string, string> hashes) = await CompleteEnvironmentFixture.PopulateGitAsync(fixture, package: false).ConfigureAwait(true);
        CancellationToken token = TestContext.Current.CancellationToken;
        SourceMapping mapping = await WorkspaceRootResolver.ResolveAsync(manifest, WorkspaceMode.Package, token).ConfigureAwait(true);
        CompositionDeclarationOptions options = new(mapping, [manifest])
        {
            ReleaseCommits = commits,
            ReleaseSnapshotHashes = hashes,
        };
        IReadOnlyList<PlatformModuleDeclaration> closure = await CompositionDeclarationClosure.LoadForConsumerAsync(options, token).ConfigureAwait(true);
        closure.Select(declaration => CompositionDeclarationClosure.Id(declaration.Declaration)).Order(StringComparer.Ordinal)
            .ShouldBe(CompleteEnvironmentFixture.SelectedOwners);

        string provenance = Path.Combine(mapping.Root, "src", "Hexalith.Platform.Composition", "Declarations", "provenance.json");
        JsonNode document = JsonNode.Parse(await File.ReadAllTextAsync(provenance, token).ConfigureAwait(true))!;
        document["projects"]!["version"] = "9.3.5";
        await File.WriteAllTextAsync(provenance, document.ToJsonString(), token).ConfigureAwait(true);

        InvalidDataException failure = await Should.ThrowAsync<InvalidDataException>(() =>
            CompositionDeclarationClosure.LoadForConsumerAsync(options, token)).ConfigureAwait(true);
        failure.Message.ShouldContain("Hexalith.Projects", customMessage: failure.Message);
        failure.Message.ShouldContain("Builds catalog version '9.3.6'");
    }

    /// <summary>Accepts a supplied snapshot with the same effective declaration defaults as the authenticated release.</summary>
    [Fact]
    public void PackageClosureAcceptsEqualSnapshotWithImplicitDefaults()
    {
        using PlatformManifestTestWorkspace workspace = new();
        CompositionDeclarationOptions options = PackageOptions(workspace.Root);
        string snapshot = Path.Combine(workspace.Root, "src", "Hexalith.Platform.Composition", "Declarations", "memories.json");
        string supplied = Path.Combine(workspace.Root, "supplied-memories.json");
        File.Copy(snapshot, supplied);
        IReadOnlyList<PlatformModuleDeclaration> closure = CompositionDeclarationClosure.Load(options with { DeclarationPaths = [supplied] });

        PlatformModuleDeclaration owner = closure.ShouldHaveSingleItem();
        CompositionDeclarationClosure.Id(owner.Declaration).ShouldBe("memories");
        Path.GetFullPath(owner.Source).ShouldBe(snapshot);
    }

    /// <summary>Verifies only the authoritative dependency closure contributes lifecycle metadata.</summary>
    [Fact]
    public void SourceClosureSelectsOnlyDeclaredTechnicalDependencies()
    {
        using PlatformManifestTestWorkspace workspace = new();
        workspace.Change("modules.0.identity.moduleId", "\"mcpcli\"");
        workspace.Change("modules.0.identity.dependencies", "[\"memories\"]");
        SourceMapping mapping = CompositionTestFiles.CreatePlatformMapping(workspace.Root);
        IReadOnlyList<PlatformModuleDeclaration> declarations = CompositionDeclarationClosure.Load(new CompositionDeclarationOptions(mapping, [workspace.Save()]) { ActiveModule = "mcpcli" });
        declarations.Select(declaration => CompositionDeclarationClosure.Id(declaration.Declaration)).Order(StringComparer.Ordinal).ShouldBe(["mcpcli", "memories"]);
        CompositionDeclarationClosure.Repository("mcpcli").ShouldBe("Hexalith.McpCli");
        Path.GetFullPath(declarations.Single(declaration => CompositionDeclarationClosure.Id(declaration.Declaration) == "memories").Source).ShouldBe(Path.Combine(workspace.Root, "references", "Hexalith.Memories", "module", "hexalith.module-manifest.v2.json"));
    }

    /// <summary>Explicit reference owners add their dependencies without changing the active owner's closure.</summary>
    /// <param name="package">Whether authenticated released declarations supply the closure.</param>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void ExplicitQualificationOwnerIsAdditive(bool package)
    {
        using PlatformManifestTestWorkspace workspace = new();
        CompositionDeclarationOptions options = package
            ? PackageOptions(workspace.Root) with { ActiveModule = "eventstore", DomainModule = false }
            : new CompositionDeclarationOptions(CompositionTestFiles.CreatePlatformMapping(workspace.Root), [workspace.Save()]) { ActiveModule = "eventstore" };
        IReadOnlyList<PlatformModuleDeclaration> original = CompositionDeclarationClosure.Load(options);
        original.Select(declaration => CompositionDeclarationClosure.Id(declaration.Declaration)).ShouldBe(["eventstore"]);
        IReadOnlyList<PlatformModuleDeclaration> expanded = CompositionDeclarationClosure.Load(options with { QualificationOwners = ["tenants"] });
        expanded.Select(declaration => CompositionDeclarationClosure.Id(declaration.Declaration)).Order(StringComparer.Ordinal).ShouldBe(["eventstore", "tenants"]);
        CompositionDeclarationClosure.Load(options).Select(declaration => CompositionDeclarationClosure.Id(declaration.Declaration)).ShouldBe(["eventstore"]);
        IReadOnlyList<PlatformModuleDeclaration> all = CompositionDeclarationClosure.Load(options with { ActiveModule = null, QualificationOwners = ["tenants"] });
        all.Select(declaration => CompositionDeclarationClosure.Id(declaration.Declaration)).Order(StringComparer.Ordinal).ShouldBe(["eventstore", "memories", "tenants"]);
    }

    /// <summary>An explicit owner preserves every declared transitive dependency of both selected owners.</summary>
    [Fact]
    public void ExplicitQualificationOwnerPreservesTransitiveDependencies()
    {
        using PlatformManifestTestWorkspace workspace = new();
        SourceMapping mapping = CompositionTestFiles.CreatePlatformMapping(workspace.Root);
        workspace.Change("modules.0.identity.moduleId", "\"mcpcli\"");
        workspace.Change("modules.0.identity.dependencies", "[\"memories\"]");
        string path = Path.Combine(workspace.Root, "references", "Hexalith.Tenants", "module", "hexalith.module-manifest.v2.json");
        JsonNode tenant = JsonNode.Parse(File.ReadAllText(path))!;
        tenant["modules"]![0]!["identity"]!["dependencies"] = new JsonArray("eventstore");
        File.WriteAllText(path, tenant.ToJsonString());
        IReadOnlyList<PlatformModuleDeclaration> expanded = CompositionDeclarationClosure.Load(new CompositionDeclarationOptions(mapping, [workspace.Save()]) { ActiveModule = "mcpcli", QualificationOwners = ["tenants"] });
        expanded.Select(declaration => CompositionDeclarationClosure.Id(declaration.Declaration)).Order(StringComparer.Ordinal).ShouldBe(["eventstore", "mcpcli", "memories", "tenants"]);
    }

    /// <summary>Verifies the shared package closure retains every source/catalog/release provenance check.</summary>
    /// <param name="fault">The provenance input to alter, or none for valid release metadata.</param>
    /// <exception cref="ArgumentOutOfRangeException">The fixture fault is unknown.</exception>
    [Theory]
    [InlineData("none")]
    [InlineData("repository")]
    [InlineData("hash")]
    [InlineData("commit")]
    [InlineData("version")]
    [InlineData("released-hash")]
    [InlineData("supplied-conflict")]
    public void PackageClosurePreservesReleaseProvenance(string fault)
    {
        using PlatformManifestTestWorkspace workspace = new();
        CompositionDeclarationOptions options = PackageOptions(workspace.Root);
        string provenancePath = Path.Combine(workspace.Root, "src", "Hexalith.Platform.Composition", "Declarations", "provenance.json");
        JsonNode provenance = JsonNode.Parse(File.ReadAllText(provenancePath))!;
        switch (fault)
        {
            case "none":
                break;
            case "repository":
                provenance["memories"]!["repository"] = "Hexalith.Foreign";
                break;
            case "hash":
                provenance["memories"]!["sha256"] = new string('0', 64);
                break;
            case "commit":
                provenance["memories"]!["commit"] = new string('b', 40);
                break;
            case "version":
                provenance["memories"]!["version"] = "2.0.0";
                break;
            case "released-hash":
                options = options with { ReleaseSnapshotHashes = new Dictionary<string, string>(options.ReleaseSnapshotHashes, StringComparer.Ordinal) { ["memories/1.0.0"] = new string('0', 64) } };
                break;
            case "supplied-conflict":
                string snapshotPath = Path.Combine(workspace.Root, "src", "Hexalith.Platform.Composition", "Declarations", "memories.json");
                JsonNode supplied = JsonNode.Parse(File.ReadAllText(snapshotPath))!;
                supplied["modules"]![0]!["lifecycle"]!["startup"] = JsonNode.Parse("{\"defaultTimeoutSeconds\":600,\"override\":{\"timeoutSeconds\":900,\"justification\":\"conflicting override\"}}");
                string suppliedPath = Path.Combine(workspace.Root, "supplied.json");
                File.WriteAllText(suppliedPath, supplied.ToJsonString());
                options = options with { DeclarationPaths = [suppliedPath] };
                break;
            default:
                throw new ArgumentOutOfRangeException(nameof(fault));
        }

        File.WriteAllText(provenancePath, provenance.ToJsonString());
        if (fault == "none")
        {
            IReadOnlyList<PlatformModuleDeclaration> declarations = CompositionDeclarationClosure.Load(options);
            declarations.Select(declaration => CompositionDeclarationClosure.Id(declaration.Declaration)).ShouldBe(["memories"]);
            CompositionDeclarationClosure.TaskRepositoryRoot(options.Mapping with { Entries = [] }, declarations.Single()).ShouldBe(Path.Combine(workspace.Root, "src", "Hexalith.Platform.Composition", "Declarations"));
        }
        else
        {
            Should.Throw<InvalidDataException>(() => CompositionDeclarationClosure.Load(options)).Message.ShouldContain("memories");
        }
    }

    /// <summary>Qualifies the exact released Tenants declaration against the production release authorities.</summary>
    /// <param name="fault">The released provenance or snapshot fault, or none for the valid release.</param>
    /// <param name="refusalText">The expected refusal diagnostic, or empty for a valid closure.</param>
    /// <exception cref="ArgumentOutOfRangeException">The fixture fault is unknown.</exception>
    [Theory]
    [InlineData("none", "")]
    [InlineData("wrong-commit", "does not match Builds catalog version '7.0.2'")]
    [InlineData("missing-commit", "commit: source provenance is unavailable")]
    [InlineData("wrong-hash", "differs from its source provenance")]
    [InlineData("missing-hash", "sha256: source provenance is unavailable")]
    [InlineData("unreleased-snapshot", "does not match Builds catalog version '7.0.2'")]
    public void ReleasedTenantsPackageClosureUsesProductionAuthorities(string fault, string refusalText)
    {
        using PlatformManifestTestWorkspace workspace = new();
        CompositionDeclarationOptions options = PackageOptions(workspace.Root);
        Dictionary<string, string> commits = new(CompositionDeclarationOptions.DefaultReleaseCommits, StringComparer.Ordinal);
        Dictionary<string, string> hashes = new(CompositionDeclarationOptions.DefaultReleaseSnapshotHashes, StringComparer.Ordinal);
        foreach (string owner in new[] { "eventstore", "memories" })
        {
            // Only the unrelated owners use fixture authorities; Tenants retains the production defaults.
            commits[owner + "/1.0.0"] = options.ReleaseCommits[owner + "/1.0.0"];
            hashes[owner + "/1.0.0"] = options.ReleaseSnapshotHashes[owner + "/1.0.0"];
        }

        options = options with { ActiveModule = "tenants", ReleaseCommits = commits, ReleaseSnapshotHashes = hashes };
        string catalog = Path.Combine(workspace.Root, "references", "Hexalith.Builds", "Props", "Directory.Packages.props");
        File.WriteAllText(catalog, File.ReadAllText(catalog).Replace("<HexalithTenantsVersion>1.0.0", "<HexalithTenantsVersion>7.0.2", StringComparison.Ordinal));
        string directory = Path.Combine(workspace.Root, "src", "Hexalith.Platform.Composition", "Declarations");
        string snapshot = Path.Combine(directory, "tenants.json");
        byte[] released = File.ReadAllBytes(Path.Combine(PlatformManifestTestWorkspace.RepositoryRoot, "test", "fixtures", "module", "platform", "tenants-7.0.2.json"));
        const string releasedHash = "1588f3428ec29296c452fdd35bf95146142315aad3ad8ceb934e7a791f1fb522";
        Convert.ToHexStringLower(SHA256.HashData(released)).ShouldBe(releasedHash);
        File.WriteAllBytes(snapshot, released);
        string provenancePath = Path.Combine(directory, "provenance.json");
        JsonNode provenance = JsonNode.Parse(File.ReadAllText(provenancePath))!;

        // Exact owner v7.0.2 tag; the offline fixture preserves its manifest bytes.
        JsonObject tenantProvenance = new()
        {
            ["repository"] = "Hexalith.Tenants",
            ["commit"] = "143cec60a3f5bb1831fa57f35c510880ceb788d8",
            ["version"] = "7.0.2",
            ["source"] = "module/hexalith.module-manifest.v2.json",
            ["sha256"] = releasedHash,
        };
        provenance["tenants"] = tenantProvenance;
        switch (fault)
        {
            case "none":
                break;
            case "wrong-commit":
                tenantProvenance["commit"] = new string('b', 40);
                break;
            case "missing-commit":
                _ = tenantProvenance.Remove("commit");
                break;
            case "wrong-hash":
                tenantProvenance["sha256"] = new string('0', 64);
                break;
            case "missing-hash":
                _ = tenantProvenance.Remove("sha256");
                break;
            case "unreleased-snapshot":
                File.AppendAllText(snapshot, "\n");
                tenantProvenance["sha256"] = Convert.ToHexStringLower(SHA256.HashData(File.ReadAllBytes(snapshot)));
                break;
            default:
                throw new ArgumentOutOfRangeException(nameof(fault));
        }

        File.WriteAllText(provenancePath, provenance.ToJsonString());
        if (fault == "none")
        {
            IReadOnlyList<PlatformModuleDeclaration> declarations = CompositionDeclarationClosure.Load(options);
            declarations.Select(declaration => CompositionDeclarationClosure.Id(declaration.Declaration)).Order(StringComparer.Ordinal).ShouldBe(["eventstore", "memories", "tenants"]);
            Path.GetFullPath(declarations.Single(declaration => CompositionDeclarationClosure.Id(declaration.Declaration) == "tenants").Source).ShouldBe(snapshot);
        }
        else
        {
            InvalidDataException refusal = Should.Throw<InvalidDataException>(() => CompositionDeclarationClosure.Load(options));
            refusal.Message.ShouldContain("Hexalith.Tenants");
            refusal.Message.ShouldContain(refusalText);
        }
    }

    /// <summary>Verifies malformed release inputs become diagnostics-compatible declaration refusals.</summary>
    /// <param name="fault">The malformed input.</param>
    [Theory]
    [InlineData("provenance-json")]
    [InlineData("provenance-owner")]
    [InlineData("provenance-shape")]
    [InlineData("snapshot-json")]
    [InlineData("snapshot-modules")]
    [InlineData("catalog-xml")]
    [InlineData("catalog-json")]
    [InlineData("catalog-null")]
    [InlineData("catalog-shape")]
    public void MalformedReleaseMetadataBecomesInvalidData(string fault)
    {
        ArgumentNullException.ThrowIfNull(fault);
        using PlatformManifestTestWorkspace workspace = new();
        CompositionDeclarationOptions options = PackageOptions(workspace.Root);
        string directory = Path.Combine(workspace.Root, "src", "Hexalith.Platform.Composition", "Declarations");
        if (fault.StartsWith("provenance", StringComparison.Ordinal))
        {
            string malformed = fault switch
            {
                "provenance-json" => "{",
                "provenance-owner" => "{}",
                _ => "[]",
            };
            File.WriteAllText(Path.Combine(directory, "provenance.json"), malformed);
        }
        else if (fault.StartsWith("snapshot", StringComparison.Ordinal))
        {
            string snapshot = Path.Combine(directory, "eventstore.json");
            File.WriteAllText(snapshot, fault == "snapshot-json" ? "{" : "{\"modules\":[]}");
            string hash = Convert.ToHexStringLower(SHA256.HashData(File.ReadAllBytes(snapshot)));
            string provenancePath = Path.Combine(directory, "provenance.json");
            JsonNode provenance = JsonNode.Parse(File.ReadAllText(provenancePath))!;
            provenance["eventstore"]!["sha256"] = hash;
            File.WriteAllText(provenancePath, provenance.ToJsonString());
            options = options with { ReleaseSnapshotHashes = new Dictionary<string, string>(options.ReleaseSnapshotHashes, StringComparer.Ordinal) { ["eventstore/1.0.0"] = hash } };
        }
        else if (fault == "catalog-xml")
        {
            File.WriteAllText(Path.Combine(workspace.Root, "references", "Hexalith.Builds", "Props", "Directory.Packages.props"), "<Project>");
        }
        else
        {
            options = options with { Workspace = workspace.Root };
            string mapping = Path.Combine(workspace.Root, "source-mapping");
            _ = Directory.CreateDirectory(mapping);
            string malformed = fault switch
            {
                "catalog-json" => "{",
                "catalog-null" => "null",
                _ => "{}",
            };
            File.WriteAllText(Path.Combine(mapping, "catalog-versions.json"), malformed);
        }

        InvalidDataException refusal = Should.Throw<InvalidDataException>(() => CompositionDeclarationClosure.Load(options));
        refusal.Message.ShouldContain(workspace.Root);
        if (fault.StartsWith("catalog", StringComparison.Ordinal))
        {
            Should.Throw<InvalidDataException>(() => options.CatalogVersion("eventstore", directory)).Message.ShouldContain("eventstore");
        }
    }

    /// <summary>Creates explicit offline package snapshots with fixture-only release authorities.</summary>
    /// <param name="root">The isolated repository root.</param>
    /// <returns>The fixture declaration authorities.</returns>
    internal static CompositionDeclarationOptions PackageOptions(string root)
    {
        SourceMapping source = CompositionTestFiles.CreatePlatformMapping(root);
        string directory = Path.Combine(root, "src", "Hexalith.Platform.Composition", "Declarations");
        _ = Directory.CreateDirectory(directory);
        JsonObject provenance = [];
        Dictionary<string, string> commits = [with(StringComparer.Ordinal)];
        Dictionary<string, string> hashes = [with(StringComparer.Ordinal)];
        foreach (string owner in new[] { "eventstore", "tenants", "memories" })
        {
            string repository = CompositionDeclarationClosure.Repository(owner);
            string declaration = Path.Combine(source.Entries.Single(entry => entry.Identity == repository).Path!, "module", "hexalith.module-manifest.v2.json");
            byte[] bytes = File.ReadAllBytes(declaration);
            File.WriteAllBytes(Path.Combine(directory, owner + ".json"), bytes);
            string hash = Convert.ToHexStringLower(SHA256.HashData(bytes));
            commits[owner + "/1.0.0"] = new string('a', 40);
            hashes[owner + "/1.0.0"] = hash;
            provenance[owner] = new JsonObject { ["repository"] = repository, ["commit"] = new string('a', 40), ["version"] = "1.0.0", ["source"] = "module/hexalith.module-manifest.v2.json", ["sha256"] = hash };
        }

        File.WriteAllText(Path.Combine(directory, "provenance.json"), provenance.ToJsonString());
        string catalog = Path.Combine(root, "references", "Hexalith.Builds", "Props", "Directory.Packages.props");
        _ = Directory.CreateDirectory(Path.GetDirectoryName(catalog)!);
        File.WriteAllText(catalog, "<Project><PropertyGroup><HexalithEventStoreVersion>1.0.0</HexalithEventStoreVersion><HexalithTenantsVersion>1.0.0</HexalithTenantsVersion><HexalithMemoriesVersion>1.0.0</HexalithMemoriesVersion></PropertyGroup></Project>");
        return new CompositionDeclarationOptions(source with { Mode = WorkspaceMode.Package }, [])
        {
            PlatformRoot = root,
            ActiveModule = "memories",
            ReleaseCommits = commits,
            ReleaseSnapshotHashes = hashes,
        };
    }

    private static async Task<CompositionDeclarationOptions> ProjectsSourceOptionsAsync(string root, IReadOnlyList<string> dependencies, string format = "none")
    {
        SourceMapping fixture = CompleteEnvironmentFixture.CreateSourceOptions(root).Mapping;
        SourceMapping mapping = fixture with
        {
            ActiveModule = "Hexalith.Projects",
            Entries = [
                .. fixture.Entries.Where(entry => entry.Identity is not ("Hexalith.Platform" or "Hexalith.Projects")),
                new SourceMappingEntry("Hexalith.Projects", "source", root),
            ],
            PlatformIdentity = fixture.PlatformIdentity! with { IsPlatformRepository = false, PlatformPath = Path.Combine(root, "references", "Hexalith.Platform") },
        };
        string manifest = CompleteEnvironmentFixture.WriteManifest(root, "projects", dependencies);
        CancellationToken token = TestContext.Current.CancellationToken;
        if (format == "bom")
        {
            string text = await File.ReadAllTextAsync(manifest, token).ConfigureAwait(true);
            await File.WriteAllTextAsync(manifest, text, new UTF8Encoding(encoderShouldEmitUTF8Identifier: true), token).ConfigureAwait(true);
        }
        else if (format == "large")
        {
            await File.AppendAllTextAsync(manifest, new string(' ', 128 * 1024), token).ConfigureAwait(true);
        }

        _ = await WorkspaceGitFixture.RunGitAsync(root, "init", "-b", "main").ConfigureAwait(true);
        _ = await WorkspaceGitFixture.RunGitAsync(root, "add", "--", Path.GetRelativePath(root, manifest)).ConfigureAwait(true);
        _ = await WorkspaceGitFixture.RunGitAsync(root, "-c", "user.name=Workspace Test", "-c", "user.email=workspace@example.invalid", "commit", "-m", "fixture Projects declaration").ConfigureAwait(true);
        return new CompositionDeclarationOptions(mapping, [manifest]) { ActiveModule = "projects" };
    }
}
