// <copyright file="CandidateRelease.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.CandidatePolicy;

using System.IO.Compression;
using System.Security.Cryptography;
using System.Text.Json;
using System.Xml.Linq;

using Hexalith.Builds.Tooling.Filesystem;
using Hexalith.Builds.Tooling.Runtime;
using Hexalith.Builds.Tooling.Workspace;

/// <summary>Builds only enrolled projects and seals the expected identities before any consumer starts.</summary>
internal static class CandidateRelease
{
    /// <summary>Creates a private feed from the exact selected checkout.</summary>
    /// <param name="authority">Authenticated selection.</param>
    /// <param name="mapping">Selected package mapping.</param>
    /// <param name="pins">Verified catalog versions.</param>
    /// <param name="workspace">Private run workspace.</param>
    /// <param name="token">Startup bound.</param>
    /// <returns>Expected v1 assembly identities.</returns>
    /// <exception cref="CandidatePolicyException">An enrolled build or dependency is unavailable.</exception>
    internal static async Task<JsonElement> PrepareAsync(CandidatePolicyBinding authority, SourceMapping mapping, IReadOnlyDictionary<string, string> pins, string workspace, CancellationToken token)
    {
        CandidateArtifactMap map = mapping.Candidate!;
        string repository = authority.Candidate.GetProperty("repository").GetString()!;
        string module = authority.Candidate.GetProperty("moduleId").GetString()!;
        string revision = authority.Candidate.GetProperty("committedRevision").GetString()!;
        string directory = map.DirectoryPath;
        if (mapping.Mode != WorkspaceMode.Package || !mapping.HasGit || map.Owner != mapping.ActiveModule
            || repository != "Hexalith/" + map.Owner || map.Owner != CompositionDeclarationClosure.Repository(module)
            || directory != Path.Combine(workspace, "candidate") || Directory.Exists(directory)
            || !map.Artifacts.SequenceEqual(authority.Artifacts ?? [])
            || map.Artifacts.Count == 0 || !map.Artifacts.Any(a => a.Project is not null)
            || map.Artifacts.Select(a => a.Id).Distinct(StringComparer.OrdinalIgnoreCase).Count() != map.Artifacts.Count)
        {
            throw CandidatePolicyException.Artifact(module, "candidate-build-inventory-required");
        }

        CompositionWorkspace.CreatePrivateDirectory(map.Feed);
        string outputs = Path.Combine(directory, "release");
        XElement sources = new("packageSources", new XElement("clear"), Source("public", "https://api.nuget.org/v3/index.json"));
        IEnumerable<string> packages = map.Artifacts.Where(spec => map.Package(spec.Id) is not null).Select(spec => spec.Id);
        sources.Add(Source("candidate", map.Feed));
        XElement candidate = new("packageSource", new XAttribute("key", "candidate"), packages.Select(Pattern), Pattern(map.Owner), Pattern(map.Owner + ".*"));
        XElement other = new("packageSource", new XAttribute("key", "public"), Pattern("*"));
        XElement routes = new("packageSourceMapping", candidate, other);
        Dictionary<string, string> released = [with(StringComparer.Ordinal)];
        if (map.DeclarationBinding is not null)
        {
            string verified = Path.Combine(directory, "verified");
            CompositionWorkspace.CreatePrivateDirectory(verified);
            foreach (CandidateArtifact dependency in map.Artifacts.Where(item => item.Catalog is not null))
            {
                try
                {
                    if (!Name(dependency.Id) || !Name(dependency.Version) || pins.GetValueOrDefault(dependency.Id) != dependency.Version)
                    {
                        throw CandidatePolicyException.Artifact(dependency.Id);
                    }

                    released.Add(dependency.Id, LockedIdentity(mapping, dependency, verified));
                }
                catch (Exception exception) when (exception is IOException or InvalidOperationException or InvalidDataException or UnauthorizedAccessException or JsonException or System.Xml.XmlException or KeyNotFoundException)
                {
                    throw CandidatePolicyException.Artifact(dependency.Id);
                }
            }

            sources.Add(Source("verified", verified));
            routes.Add(new XElement("packageSource", new XAttribute("key", "verified"), released.Keys.Select(Pattern)));
        }

        new XDocument(new XElement("configuration", sources, routes)).Save(map.Config);
        List<object> items = [];

        // Libraries precede their dependents. Enrollment orders peers of the same kind.
        foreach (CandidateArtifact spec in map.Artifacts.OrderBy(a => a.Kind switch { "contracts" => 0, "server" or "extension" => 1, _ => 2 }))
        {
            string id = spec.Id;
            if (spec.Kind is not ("contracts" or "server" or "extension" or "service" or "tool" or "test" or "other")
                || !Name(id) || !Name(spec.Version) || spec.Consumers.Count == 0 || spec.Consumers.Any(c => !Name(c.Key) || c.Value is not ("composed-host" or "mcpcli" or "tests"))
                || (spec.Project is null) != (spec.Catalog is not null) || (spec.Catalog is null) != (id == map.Owner || id.StartsWith(map.Owner + ".", StringComparison.Ordinal))
                || ((spec.Kind is "contracts" or "server" or "extension" || spec.Catalog is not null) && pins.GetValueOrDefault(id) != spec.Version))
            {
                throw CandidatePolicyException.Artifact(id, "candidate-build-inventory-required");
            }

            try
            {
                string identity;
                if (spec.Project is not null)
                {
                    await RequireCleanAsync(mapping.Root, revision, id, token).ConfigureAwait(false);
                    CompositionProcessResult tracked = await GitWorkspaceProcess.RunAsync(mapping.Root, token, "ls-tree", "-z", revision, "--", spec.Project).ConfigureAwait(false);
                    if (tracked.ExitCode != 0 || !PlatformIdentityResolver.IsRegularBlob(tracked.Output, spec.Project)
                        || !RepositoryPathResolver.TryResolveExistingFile(mapping.Root, spec.Project, out string project)
                        || Path.GetFileName(project) != id + ".csproj" || Path.GetRelativePath(mapping.Root, project) != spec.Project
                        || spec.Project.StartsWith("references/", StringComparison.Ordinal))
                    {
                        throw CandidatePolicyException.Artifact(id, "candidate-project-required");
                    }

                    IReadOnlyDictionary<string, string> environment = SourceMappingMaterializer.Environment(mapping, workspace);
                    string[] packageOptions = [];
                    if (map.DeclarationBinding is not null)
                    {
                        packageOptions =
                        [
                            "-p:HexalithCandidatePackages=true", "-p:HexalithUsePublishedSdkForHostedTests=true",
                            "-p:CentralPackageTransitivePinningEnabled=true",
                            "-p:Hexalith1BuildPackageProps=" + Path.Combine(workspace, "source-mapping", "pinned-tree", "Props", "Directory.Packages.props"),
                        ];
                    }

                    string[] options =
                    [
                        project, "-c", "Release", "--artifacts-path", outputs, "--disable-build-servers", "-m:1", "-nodeReuse:false",
                        .. packageOptions,
                        "-p:GeneratePackageOnBuild=false", "-p:ContinuousIntegrationBuild=true", "-p:UseHexalithProjectReferences=false",

                        // Attempt identity belongs to the sealed producer evidence, never the reviewed bytes.
                        "-p:InformationalVersion=" + spec.Version + "+" + revision, "-p:Deterministic=true",
                        "-p:PathMap=\"" + mapping.Root + "=/_/owner," + workspace + "=/_/run\"",
                        "-p:RepositoryCommit=" + revision, "-p:RepositoryUrl=https://github.com/" + repository,
                        "-p:Version=" + spec.Version, "-p:PackageVersion=" + spec.Version, "-p:RestoreConfigFile=" + map.Config,
                    ];
                    await RunAsync(["build", .. options]).ConfigureAwait(false);
                    if (map.DeclarationBinding is not null)
                    {
                        using JsonDocument assets = JsonDocument.Parse(await File.ReadAllBytesAsync(Path.Combine(outputs, "obj", id, "project.assets.json"), token).ConfigureAwait(false));
                        VerifyProducer(map, id, assets.RootElement);
                    }

                    string body = Path.Combine(outputs, "bin", id, "release", id + ".dll");
                    identity = Hash(body);
                    if (spec.Kind is "contracts" or "server" or "extension")
                    {
                        await RunAsync(["pack", .. options, "--no-build", "--output", map.Feed]).ConfigureAwait(false);
                        string archive = Path.Combine(map.Feed, id + "." + spec.Version + ".nupkg");
                        NormalizePrivatePackage(archive);
                        FileStream package = File.OpenRead(archive);
                        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable lifetime = package.ConfigureAwait(false);
                        map.Archives.Add(id, Convert.ToBase64String(await SHA512.HashDataAsync(package, token).ConfigureAwait(false)));
                        if (ArchiveIdentity(package, spec, repository, revision) != identity)
                        {
                            throw CandidatePolicyException.Artifact(id);
                        }
                    }

                    async Task RunAsync(string[] arguments)
                    {
                        CompositionProcessResult result = await CompositionProcess.RunAsync(
                            CompositionProcess.CreateStartInfo("dotnet", arguments, mapping.Root, environment), TimeSpan.FromMinutes(10), token).ConfigureAwait(false);
                        if (!result.Started || result.TimedOut || result.ExitCode != 0)
                        {
                            throw CandidatePolicyException.Artifact(id, "candidate-release-build-failed");
                        }
                    }
                }
                else
                {
                    identity = released.GetValueOrDefault(id) ?? LockedIdentity(mapping, spec);
                }

                items.Add(new
                {
                    artifactId = id,
                    moduleId = spec.Catalog?.ModuleId ?? module,
                    kind = spec.Kind,
                    version = spec.Version,
                    repository = spec.Catalog?.Repository ?? repository,
                    committedRevision = spec.Catalog?.CommittedRevision ?? revision,
                    configuration = "Release",
                    contentIdentity = identity,
                });
            }
            catch (Exception exception) when (exception is IOException or InvalidDataException or UnauthorizedAccessException or InvalidOperationException or JsonException or System.Xml.XmlException or KeyNotFoundException)
            {
                throw CandidatePolicyException.Artifact(id);
            }
        }

        await RequireCleanAsync(mapping.Root, revision, map.Owner, token).ConfigureAwait(false);
        return JsonSerializer.SerializeToElement(new { state = "populated", items });
    }

    /// <summary>Requires the complete package closure of each producer before packing or accepting its entry.</summary>
    /// <param name="map">Runner-owned feed, cache and enrolled artifacts.</param>
    /// <param name="producer">Measured owner project.</param>
    /// <param name="assets">Resolved NuGet graph.</param>
    /// <exception cref="CandidatePolicyException">An edge or cached body differs.</exception>
    internal static void VerifyProducer(CandidateArtifactMap map, string producer, JsonElement assets)
    {
        const string owner = "Hexalith.Memories.";
        const string contracts = MemoriesCandidate.Contracts;
        const string telemetry = owner + "Telemetry";
        const string defaults = owner + "ServiceDefaults";
        const string store = owner + "EventStore";
        const string extension = owner + "EventStoreExtensions";
        string[] domain =
        [
            "Hexalith.Commons.UniqueIds", "Hexalith.EventStore.Contracts", "Hexalith.EventStore.Client",
            "Hexalith.EventStore.DomainService", "Hexalith.EventStore.ServiceDefaults", contracts, store,
        ];
        HashSet<string> required = producer switch
        {
            contracts or MemoriesCandidate.Telemetry or telemetry => [],
            defaults => [contracts, telemetry],
            store => ["Hexalith.Commons.UniqueIds", "Hexalith.EventStore.Contracts", contracts],
            extension => [.. domain],
            "Hexalith.Memories.DomainService" => [.. domain, extension],
            "Hexalith.Memories.Server" => [.. domain, MemoriesCandidate.Telemetry, defaults, telemetry],
            "Hexalith.Memories.AccessTelemetry.Clock" or "Hexalith.Memories.AccessTelemetry" => [contracts, MemoriesCandidate.Telemetry, defaults, telemetry],
            MemoriesCandidate.Test => [contracts, MemoriesCandidate.Telemetry],
            _ => throw CandidatePolicyException.Artifact(producer),
        };
        if (!assets.GetProperty("packageFolders").EnumerateObject().Select(folder => Path.TrimEndingDirectorySeparator(folder.Name)).SequenceEqual([map.Cache]))
        {
            throw CandidatePolicyException.Artifact(producer);
        }

        foreach (JsonProperty library in assets.GetProperty("libraries").EnumerateObject())
        {
            string id = library.Name.Split('/')[0];
            if (library.Value.GetProperty("type").GetString() != "package")
            {
                throw CandidatePolicyException.Artifact(id);
            }

            if (!id.StartsWith("Hexalith.", StringComparison.OrdinalIgnoreCase))
            {
                continue;
            }

            string relative = library.Name.ToLowerInvariant();
            if (!required.Remove(id) || map.Artifacts.SingleOrDefault(item => item.Id == id) is not { } spec
                || library.Name != id + "/" + spec.Version || library.Value.GetProperty("path").GetString() != relative)
            {
                throw CandidatePolicyException.Artifact(id);
            }

            string folder = Path.Combine(map.Cache, relative);
            string archive = (id + "." + spec.Version + ".nupkg").ToLowerInvariant();
            string origin = spec.Catalog is null
                ? Path.Combine(map.Feed, id + "." + spec.Version + ".nupkg")
                : Path.Combine(map.DirectoryPath, "verified", archive);
            string body = Path.Combine(folder, "lib", "net11.0", id + ".dll");
            string cached = Path.Combine(folder, archive);
            if (!File.Exists(cached) || !File.Exists(origin) || !File.Exists(body)
                || !File.ReadAllBytes(cached).AsSpan().SequenceEqual(File.ReadAllBytes(origin)))
            {
                throw CandidatePolicyException.Artifact(id);
            }

            using FileStream source = File.OpenRead(origin);
            if (spec.Catalog is null && Convert.ToBase64String(SHA512.HashData(source)) != map.Archives.GetValueOrDefault(id))
            {
                throw CandidatePolicyException.Artifact(id);
            }

            source.Position = 0;
            using ZipArchive package = new(source, ZipArchiveMode.Read);
            using Stream member = package.Entries.Single(entry => entry.FullName == "lib/net11.0/" + id + ".dll").Open();
            string digest = Hash(body);
            if ("sha256:" + Convert.ToHexStringLower(SHA256.HashData(member)) != digest
                || (spec.Catalog is not null && spec.Catalog.ContentIdentity != digest))
            {
                throw CandidatePolicyException.Artifact(id);
            }
        }

        if (required.Count != 0)
        {
            throw CandidatePolicyException.Artifact(required.First());
        }
    }

    /// <summary>Fixes ZIP timestamps before NuGet records the private package SHA-512 in downstream .deps.json.</summary>
    /// <param name="path">New unsigned candidate pack, before hashing or restoring.</param>
    /// <exception cref="InvalidDataException">The pack is linked or signed.</exception>
    private static void NormalizePrivatePackage(string path)
    {
        if (new FileInfo(path).LinkTarget is not null)
        {
            throw new InvalidDataException();
        }

        string output = path + ".normalized";
        using (ZipArchive source = ZipFile.OpenRead(path))
        using (ZipArchive target = ZipFile.Open(output, ZipArchiveMode.Create))
        {
            foreach (ZipArchiveEntry entry in source.Entries)
            {
                if (entry.FullName.Equals(".signature.p7s", StringComparison.OrdinalIgnoreCase))
                {
                    throw new InvalidDataException();
                }

                ZipArchiveEntry copy = target.CreateEntry(entry.FullName);
                copy.LastWriteTime = new DateTimeOffset(2000, 1, 1, 0, 0, 0, TimeSpan.Zero);
                copy.ExternalAttributes = entry.ExternalAttributes;
                using Stream input = entry.Open();
                using Stream destination = copy.Open();
                input.CopyTo(destination);
            }
        }

        File.Move(output, path, overwrite: true);
    }

    private static bool Name(string? value) => value is { Length: > 0 and <= 180 } && char.IsAsciiLetterOrDigit(value[0])
        && value.All(c => char.IsAsciiLetterOrDigit(c) || c is '.' or '-' or '_');

    private static XElement Pattern(string id) => new("package", new XAttribute("pattern", id));

    private static XElement Source(string name, string value) => new("add", new XAttribute("key", name), new XAttribute("value", value));

    private static string LockedIdentity(SourceMapping mapping, CandidateArtifact spec, string? verified = null)
    {
        CandidateCatalogPin pin = spec.Catalog!;
        string platform = mapping.PlatformIdentity!.PlatformPath;
        bool supplement = mapping.Candidate?.DeclarationBinding is not null && spec.Id == "Hexalith.Commons.UniqueIds";
        string path = supplement ? Path.Combine(platform, "eng", "candidate-consumer", "support.lock.json") : Path.Combine(platform, "eng", "owner-packages.lock.json");
        using JsonDocument owners = JsonDocument.Parse(File.ReadAllBytes(path));
        if (supplement && (owners.RootElement.GetProperty("schemaVersion").GetInt32() != 1
            || owners.RootElement.GetProperty("catalogCommit").GetString() != mapping.EffectiveCatalogCommit))
        {
            throw CandidatePolicyException.Artifact(spec.Id);
        }

        JsonElement locked = owners.RootElement.GetProperty("packages").EnumerateArray().Single(p => p.GetProperty("id").GetString() == spec.Id);
        string id = spec.Id.ToLowerInvariant();
        string version = spec.Version.ToLowerInvariant();
        string packages = Environment.GetEnvironmentVariable("NUGET_PACKAGES") ?? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".nuget", "packages");
        string archive = Path.Combine(packages, id, version, id + "." + version + ".nupkg");
        if (verified is not null)
        {
            string copy = Path.Combine(verified, Path.GetFileName(archive));
            File.Copy(archive, copy);
            archive = copy;
        }

        using FileStream stream = File.OpenRead(archive);
        bool mismatch = locked.GetProperty("version").GetString() != spec.Version || Convert.ToBase64String(SHA512.HashData(stream)) != locked.GetProperty("contentHash").GetString()
            || pin.Repository != "Hexalith/" + CompositionDeclarationClosure.Repository(pin.ModuleId)
            || ArchiveIdentity(stream, spec, pin.Repository, pin.CommittedRevision) != pin.ContentIdentity;
        return mismatch ? throw CandidatePolicyException.Artifact(spec.Id) : pin.ContentIdentity;
    }

    private static string ArchiveIdentity(Stream stream, CandidateArtifact spec, string repository, string revision)
    {
        stream.Position = 0;
        using ZipArchive package = new(stream, ZipArchiveMode.Read, leaveOpen: true);
        using Stream nuspec = package.Entries.Single(entry => entry.FullName == spec.Id + ".nuspec").Open();
        XElement metadata = XDocument.Load(nuspec).Descendants().Single(element => element.Name.LocalName == "metadata");
        XElement source = metadata.Elements().Single(element => element.Name.LocalName == "repository");
        if ((string?)source.Attribute("commit") != revision || (string?)source.Attribute("url") != "https://github.com/" + repository
            || metadata.Elements().Single(e => e.Name.LocalName == "id").Value != spec.Id
            || metadata.Elements().Single(e => e.Name.LocalName == "version").Value != spec.Version)
        {
            throw CandidatePolicyException.Artifact(spec.Id);
        }

        using Stream body = package.Entries.Single(entry => entry.FullName == "lib/net11.0/" + spec.Id + ".dll").Open();
        return "sha256:" + Convert.ToHexStringLower(SHA256.HashData(body));
    }

    private static string Hash(string path)
    {
        using FileStream file = File.OpenRead(path);
        return "sha256:" + Convert.ToHexStringLower(SHA256.HashData(file));
    }

    private static async Task RequireCleanAsync(string root, string revision, string id, CancellationToken token)
    {
        CompositionProcessResult head = await GitWorkspaceProcess.RunAsync(root, token, "rev-parse", "HEAD").ConfigureAwait(false);
        CompositionProcessResult dirty = await GitWorkspaceProcess.RunAsync(root, token, "status", "--porcelain", "--untracked-files=all", "--ignored=matching", "--ignore-submodules=none").ConfigureAwait(false);
        if (head.ExitCode != 0 || head.Output.Trim() != revision || dirty.ExitCode != 0 || dirty.Output.Length != 0 || dirty.OutputTruncated)
        {
            throw CandidatePolicyException.Artifact(id, "clean-exact-candidate-checkout-required");
        }
    }
}
