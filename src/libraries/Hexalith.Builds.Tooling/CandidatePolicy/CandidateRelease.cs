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
        new XDocument(new XElement("configuration", sources, new XElement("packageSourceMapping", candidate, other))).Save(map.Config);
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
                    string[] options =
                    [
                        project, "-c", "Release", "--artifacts-path", outputs, "--disable-build-servers", "-m:1", "-nodeReuse:false",
                        "-p:GeneratePackageOnBuild=false", "-p:ContinuousIntegrationBuild=true", "-p:UseHexalithProjectReferences=false",
                        "-p:InformationalVersion=" + spec.Version + "+" + revision + "." + authority.RunId + "." + authority.AttemptId,
                        "-p:RepositoryCommit=" + revision, "-p:RepositoryUrl=https://github.com/" + repository,
                        "-p:Version=" + spec.Version, "-p:PackageVersion=" + spec.Version, "-p:RestoreConfigFile=" + map.Config,
                    ];
                    await RunAsync(["build", .. options]).ConfigureAwait(false);
                    string body = Path.Combine(outputs, "bin", id, "release", id + ".dll");
                    identity = Hash(body);
                    if (spec.Kind is "contracts" or "server" or "extension")
                    {
                        await RunAsync(["pack", .. options, "--no-build", "--output", map.Feed]).ConfigureAwait(false);
                        string archive = Path.Combine(map.Feed, id + "." + spec.Version + ".nupkg");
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
                    identity = LockedIdentity(mapping, spec);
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

    private static bool Name(string? value) => value is { Length: > 0 and <= 180 } && char.IsAsciiLetterOrDigit(value[0])
        && value.All(c => char.IsAsciiLetterOrDigit(c) || c is '.' or '-' or '_');

    private static XElement Pattern(string id) => new("package", new XAttribute("pattern", id));

    private static XElement Source(string name, string value) => new("add", new XAttribute("key", name), new XAttribute("value", value));

    private static string LockedIdentity(SourceMapping mapping, CandidateArtifact spec)
    {
        CandidateCatalogPin pin = spec.Catalog!;
        string platform = mapping.PlatformIdentity!.PlatformPath;
        using JsonDocument owners = JsonDocument.Parse(File.ReadAllBytes(Path.Combine(platform, "eng", "owner-packages.lock.json")));
        JsonElement locked = owners.RootElement.GetProperty("packages").EnumerateArray().Single(p => p.GetProperty("id").GetString() == spec.Id);
        string id = spec.Id.ToLowerInvariant();
        string version = spec.Version.ToLowerInvariant();
        string packages = Environment.GetEnvironmentVariable("NUGET_PACKAGES") ?? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".nuget", "packages");
        string archive = Path.Combine(packages, id, version, id + "." + version + ".nupkg");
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
