// <copyright file="SourceMappingValidationTask.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.Workspace;

using System.Text.Json;

using Microsoft.Build.Framework;

/// <summary>Rejects package copies of source identities and project paths outside mapped roots.</summary>
public sealed class SourceMappingValidationTask : ITask
{
    /// <inheritdoc />
    public IBuildEngine BuildEngine { get; set; } = null!;

    /// <inheritdoc />
    public ITaskHost HostObject { get; set; } = null!;

    /// <summary>Gets or sets the persisted mapping path.</summary>
    [Required]
    public string MappingFile { get; set; } = string.Empty;

    /// <summary>Gets or sets the command-resolved mapping hash.</summary>
    [Required]
    public string MappingHash { get; set; } = string.Empty;

    /// <summary>Gets or sets the NuGet project assets path.</summary>
    [Required]
    public string AssetsFile { get; set; } = string.Empty;

    /// <summary>Gets or sets the project references to validate.</summary>
#pragma warning disable CA1819 // MSBuild task parameters require an array property.
    public ITaskItem[] Projects { get; set; } = [];
#pragma warning restore CA1819

    /// <summary>Gets or sets direct package references in the project.</summary>
#pragma warning disable CA1819 // MSBuild task parameters require an array property.
    public ITaskItem[] Packages { get; set; } = [];

    /// <summary>Gets or sets centrally managed package versions.</summary>
    public ITaskItem[] PackageVersions { get; set; } = [];
#pragma warning restore CA1819

    /// <summary>Gets or sets a value indicating whether this invocation validates paths before restore only.</summary>
    public bool ProjectsOnly { get; set; }

    /// <inheritdoc />
    public bool Execute()
    {
        try
        {
            SourceMapping mapping = SourceMapping.LoadVerified(MappingFile, MappingHash);
            List<(string Identity, string Path)> sources = [];
            foreach (SourceMappingEntry entry in mapping.Entries.Where(entry => entry.Origin == "source"))
            {
                sources.Add((entry.Identity, entry.Path!));
            }

            foreach (ITaskItem project in Projects)
            {
                string requested = project.GetMetadata("FullPath");
                if (!File.Exists(requested))
                {
                    return Error("HXW006", $"Unmapped ProjectReference '{requested}' does not exist.");
                }

                bool mapped = mapping.ContainsProject(requested);
                if (!mapped)
                {
                    return Error("HXW006", $"Unmapped ProjectReference '{requested}' is outside the active module and mapped source roots.");
                }
            }

            return CheckDirectPackages(sources, mapping.Candidate) && (ProjectsOnly || CheckPackages(sources, mapping.Candidate));
        }
        catch (IOException exception)
        {
            return Error("HXW006", $"Source mapping validation failed: {exception.Message}");
        }
        catch (InvalidDataException exception)
        {
            return Error("HXW006", $"Source mapping validation failed: {exception.Message}");
        }
        catch (UnauthorizedAccessException exception)
        {
            return Error("HXW006", $"Source mapping validation failed: {exception.Message}");
        }
        catch (ArgumentException exception)
        {
            return Error("HXW006", $"Source mapping validation failed: {exception.Message}");
        }
        catch (JsonException exception)
        {
            return Error("HXW006", $"Source mapping validation failed: {exception.Message}");
        }
    }

    private bool CheckDirectPackages(IReadOnlyList<(string Identity, string Path)> sources, CandidatePolicy.CandidateArtifactMap? candidate)
    {
        foreach (ITaskItem package in Packages)
        {
            if (candidate?.Package(package.ItemSpec) is not null || candidate?.ClientAbi(package.ItemSpec) is not null)
            {
                continue;
            }

            foreach ((string identity, string path) in sources)
            {
                if (!package.ItemSpec.Equals(identity, StringComparison.OrdinalIgnoreCase)
                    && !package.ItemSpec.StartsWith(identity + ".", StringComparison.OrdinalIgnoreCase))
                {
                    continue;
                }

                string version = package.GetMetadata("VersionOverride");
                if (string.IsNullOrWhiteSpace(version))
                {
                    version = package.GetMetadata("Version");
                }

                if (string.IsNullOrWhiteSpace(version))
                {
                    version = PackageVersions.FirstOrDefault(candidate => candidate.ItemSpec.Equals(package.ItemSpec, StringComparison.OrdinalIgnoreCase))?.GetMetadata("Version") ?? "unknown";
                }

                return Error("HXW005", $"Source '{identity}' at '{path}' duplicates direct package '{package.ItemSpec}/{version}'.");
            }
        }

        return true;
    }

    private bool CheckPackages(IReadOnlyList<(string Identity, string Path)> sources, CandidatePolicy.CandidateArtifactMap? candidate)
    {
        if (!File.Exists(AssetsFile))
        {
            return Error("HXW005", $"NuGet assets file '{AssetsFile}' is missing; source/package duplicates cannot be checked.");
        }

        using JsonDocument assets = JsonDocument.Parse(File.ReadAllText(AssetsFile));
        if (assets.RootElement.ValueKind != JsonValueKind.Object
            || !assets.RootElement.TryGetProperty("libraries", out JsonElement libraries)
            || libraries.ValueKind != JsonValueKind.Object)
        {
            return Error("HXW005", $"NuGet assets file '{AssetsFile}' has no object-valued libraries; source/package duplicates cannot be checked.");
        }

        foreach (JsonProperty library in libraries.EnumerateObject())
        {
            if (library.Value.ValueKind != JsonValueKind.Object
                || !library.Value.TryGetProperty("type", out JsonElement type)
                || type.ValueKind != JsonValueKind.String)
            {
                return Error("HXW005", $"NuGet assets file '{AssetsFile}' has invalid library type for '{library.Name}'; source/package duplicates cannot be checked.");
            }

            if (type.GetString() != "package")
            {
                continue;
            }

            int separator = library.Name.LastIndexOf('/');
            if (separator <= 0)
            {
                continue;
            }

            string packageId = library.Name[..separator];
            if (candidate?.DeclarationBinding is not null && candidate.Artifacts.FirstOrDefault(item =>
                item.Catalog is not null && item.Id.Equals(packageId, StringComparison.OrdinalIgnoreCase)) is { } dependency)
            {
                string relative = (dependency.Id + "/" + dependency.Version).ToLowerInvariant();
                string archive = (dependency.Id + "." + dependency.Version + ".nupkg").ToLowerInvariant();
                string cache = Path.Combine(candidate.Cache, relative, archive);
                string body = Path.Combine(candidate.Cache, relative, "lib", "net11.0", dependency.Id + ".dll");
                string verified = Path.Combine(candidate.DirectoryPath, "verified", archive);
                if (library.Name[(separator + 1)..] != dependency.Version || library.Value.GetProperty("path").GetString() != relative
                    || !File.Exists(cache) || !File.Exists(body) || !File.Exists(verified)
                    || !assets.RootElement.GetProperty("packageFolders").EnumerateObject().Select(item => Path.TrimEndingDirectorySeparator(item.Name)).SequenceEqual([candidate.Cache])
                    || !File.ReadAllBytes(cache).AsSpan().SequenceEqual(File.ReadAllBytes(verified))
                    || "sha256:" + Convert.ToHexStringLower(System.Security.Cryptography.SHA256.HashData(File.ReadAllBytes(body))) != dependency.Catalog!.ContentIdentity)
                {
                    return Error("HXW005", $"Released '{packageId}' restore differs from its verified catalog archive.");
                }

                continue;
            }

            if (candidate?.Package(packageId) is { } expected)
            {
                string relative = (expected.Id + "/" + expected.Version).ToLowerInvariant();
                string archive = expected.Id + "." + expected.Version + ".nupkg";
                string cache = Path.Combine(candidate.Cache, relative, archive.ToLowerInvariant());
                if (library.Name[(separator + 1)..] != expected.Version || library.Value.GetProperty("path").GetString() != relative
                    || !assets.RootElement.GetProperty("packageFolders").EnumerateObject().Select(folder => Path.TrimEndingDirectorySeparator(folder.Name)).SequenceEqual([candidate.Cache])
                    || !File.Exists(cache) || !File.ReadAllBytes(cache).AsSpan().SequenceEqual(File.ReadAllBytes(Path.Combine(candidate.Feed, archive))))
                {
                    return Error("HXW005", $"Candidate '{packageId}' restore differs from its private Release feed.");
                }

                continue;
            }

            foreach ((string identity, string path) in sources)
            {
                if (packageId.Equals(identity, StringComparison.OrdinalIgnoreCase)
                    || packageId.StartsWith(identity + ".", StringComparison.OrdinalIgnoreCase))
                {
                    return Error("HXW005", $"Source '{identity}' at '{path}' duplicates restored package '{library.Name}'.");
                }
            }
        }

        return true;
    }

    private bool Error(string ruleId, string message)
    {
        BuildEngine.LogErrorEvent(new BuildErrorEventArgs(null, ruleId, MappingFile, 0, 0, 0, 0, message, null, nameof(SourceMappingValidationTask)));
        return false;
    }
}
