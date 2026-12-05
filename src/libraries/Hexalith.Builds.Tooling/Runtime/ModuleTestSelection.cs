// <copyright file="ModuleTestSelection.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.Runtime;

using System.Security.Cryptography;
using System.Text.Json;

using Hexalith.Builds.Tooling.Manifest;

/// <summary>The immutable metadata binding of one declared module test to its initial request.</summary>
/// <param name="ModuleId">The declaration owner.</param>
/// <param name="Name">The selected profile name.</param>
/// <param name="Executor">The fixed executor identity.</param>
/// <param name="Entry">The module-relative entry file.</param>
/// <param name="ManifestHash">The selected declaration bytes.</param>
/// <param name="EntryHash">The selected entry bytes.</param>
/// <param name="ExecutionTimeoutSeconds">The execution limit after readiness.</param>
/// <param name="StopTimeoutSeconds">The separate stopping bound.</param>
/// <param name="RequestedAtUtc">The initial request time.</param>
/// <param name="ExecutionDeadlineUtc">The legacy selection expiry; actual execution is recorded separately.</param>
/// <param name="CredentialExpiryUtc">The whole-second JWT expiry rounded up by less than one second from the execution expiry.</param>
/// <param name="Mode">The declared execution mode.</param>
public sealed record ModuleTestSelection(
    string ModuleId,
    string Name,
    string Executor,
    string Entry,
    string ManifestHash,
    string EntryHash,
    int ExecutionTimeoutSeconds,
    int StopTimeoutSeconds,
    DateTimeOffset RequestedAtUtc,
    DateTimeOffset ExecutionDeadlineUtc,
    DateTimeOffset CredentialExpiryUtc,
    string Mode)
{
    /// <summary>Gets the optional exact runtime selected by an owner-declared local experiment; defaults remain catalog-owned.</summary>
    [System.Text.Json.Serialization.JsonIgnore(Condition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingNull)]
    public string? DaprRuntimeVersion { get; init; }

    /// <summary>Selects exactly one test from a validated declaration, before startup.</summary>
    /// <param name="declarations">The validated declarations.</param>
    /// <param name="name">The explicit profile.</param>
    /// <param name="manifestPath">The declaration path.</param>
    /// <param name="requestedAt">The initial command time.</param>
    /// <returns>The unique binding, or null for absent or ambiguous selection.</returns>
    internal static ModuleTestSelection? Select(IReadOnlyList<PlatformModuleDeclaration> declarations, string? name, string manifestPath, DateTimeOffset requestedAt)
        => Select(declarations, name, manifestPath, requestedAt, out _);

    /// <summary>Selects a compatible batch from one manifest before resources are allocated.</summary>
    /// <param name="declarations">The validated owner declarations.</param>
    /// <param name="names">The requested names in execution order.</param>
    /// <param name="manifestPath">The single declaring manifest.</param>
    /// <param name="requestedAt">The immutable request time.</param>
    /// <returns>All selections, or an empty list for missing, duplicate or incompatible entries.</returns>
    internal static IReadOnlyList<ModuleTestSelection> SelectBatch(IReadOnlyList<PlatformModuleDeclaration> declarations, IReadOnlyList<string> names, string manifestPath, DateTimeOffset requestedAt)
        => SelectBatch(declarations, names, manifestPath, requestedAt, out _);

    /// <summary>Selects entries with a stable metadata-only refusal reason.</summary>
    /// <param name="declarations">The validated declarations.</param>
    /// <param name="names">The ordered entry names.</param>
    /// <param name="manifestPath">The declaration source.</param>
    /// <param name="requestedAt">The immutable request time.</param>
    /// <param name="refusal">The constant reason when selection fails.</param>
    /// <returns>The compatible entries or an empty list.</returns>
    internal static IReadOnlyList<ModuleTestSelection> SelectBatch(IReadOnlyList<PlatformModuleDeclaration> declarations, IReadOnlyList<string> names, string manifestPath, DateTimeOffset requestedAt, out string? refusal)
    {
        refusal = null;
        if (names.Count == 0)
        {
            refusal = "Select at least one declared suite using --profile.";
            return [];
        }

        if (names.Distinct(StringComparer.Ordinal).Count() != names.Count)
        {
            refusal = "A declared suite cannot occur more than once in a batch.";
            return [];
        }

        List<ModuleTestSelection> selections = [];
        foreach (string name in names)
        {
            ModuleTestSelection? selected = Select(declarations, name, manifestPath, requestedAt, out refusal);
            if (selected is null)
            {
                return [];
            }

            if (selections.Count > 0 && !Compatible(selections[0], selected))
            {
                refusal = "Selected suites have incompatible mode, composition, runtime, or resource requirements.";
                return [];
            }

            selections.Add(selected);
        }

        if (CombinedBudgetSeconds(selections) > (uint.MaxValue - 1L) / 1000)
        {
            refusal = "The combined batch execution and stopping allowances exceed the supported finite limit.";
            return [];
        }

        return selections;
    }

    /// <summary>Includes each entry's finite processing and stopping allowance in the overall execution bound.</summary>
    /// <param name="selections">The ordered compatible entries.</param>
    /// <returns>The finite combined seconds.</returns>
    internal static long CombinedBudgetSeconds(IReadOnlyList<ModuleTestSelection> selections) =>
        selections.Sum(selection => (long)selection.ExecutionTimeoutSeconds + selection.StopTimeoutSeconds);

    /// <summary>Rejects symlinks, nested repositories and dependency-owned files.</summary>
    /// <param name="root">The module repository root.</param>
    /// <param name="entry">The repository-relative entry.</param>
    /// <returns>Whether the existing file belongs directly to the module.</returns>
    internal static bool IsOwnedEntry(string root, string entry)
    {
        List<Diagnostics.ToolDiagnostic> diagnostics = [];
        if (ManifestPathValidator.ValidateExistingFile(entry, root, "tests.entry", diagnostics) is null
            || string.Equals(entry.Split('/')[0], "references", StringComparison.OrdinalIgnoreCase))
        {
            return false;
        }

        FileSystemInfo? current = new FileInfo(Path.GetFullPath(Path.Combine(root, entry)));
        while (current is not null && current.FullName != Path.GetFullPath(root))
        {
            if (current.LinkTarget is not null || (current is DirectoryInfo directory && (File.Exists(Path.Combine(directory.FullName, ".git")) || Directory.Exists(Path.Combine(directory.FullName, ".git")))))
            {
                return false;
            }

            current = current is FileInfo file ? file.Directory : ((DirectoryInfo)current).Parent;
        }

        return current is not null;
    }

    /// <summary>Checks that two suites can share one composed environment.</summary>
    /// <param name="first">The environment's owner suite.</param>
    /// <param name="next">The suite that would reuse it.</param>
    /// <returns>Whether owner, mode, composition, runtime and resource requirements agree.</returns>
    internal static bool Compatible(ModuleTestSelection first, ModuleTestSelection next) =>
        !CompositionFixtureProducer.IsFixtureTest(first) && !CompositionFixtureProducer.IsFixtureTest(next)
        && first.ModuleId == next.ModuleId && first.Mode == next.Mode && first.ManifestHash == next.ManifestHash
        && first.DaprRuntimeVersion == next.DaprRuntimeVersion
        && (first is { ModuleId: "memories", Name: "functional-retention" }) == (next is { ModuleId: "memories", Name: "functional-retention" });

    /// <summary>Checks whether the selected suite requires the sealed Projects companion.</summary>
    /// <returns>Whether ordinary package startup is disallowed for this profile.</returns>
    internal bool RequiresPreparedProjectsOwner() =>
        ModuleId == "projects" && Name == "durable-story-7-1-package" && Mode == "package";

    /// <summary>Gets whether the suite needs an owner retention gate or access observation, which attached runs never share.</summary>
    /// <returns>Whether the suite cannot run as a runner-owned attached run.</returns>
    internal bool RequiresOwnerGate() => DaprRuntimeVersion is not null || this is { ModuleId: "memories", Name: "functional-retention" }
        || CompositionFixtureProducer.IsFixtureTest(this);

    /// <summary>Checks ownership and bytes again at the execution boundary.</summary>
    /// <param name="manifestPath">The original declaration.</param>
    /// <returns>Whether the selected inputs remain unchanged and owned.</returns>
    internal bool MatchesSource(string manifestPath)
    {
        try
        {
            string root = ManifestPathValidator.FindRepositoryRoot(Path.GetFullPath(manifestPath));
            PlatformManifestValidationResult current = PlatformManifestValidator.Validate([manifestPath]);
            return current.IsValid && Select(current.Declarations!, Name, manifestPath, RequestedAtUtc) == this
                && IsOwnedEntry(root, Entry) && Hash(manifestPath) == ManifestHash && Hash(Path.Combine(root, Entry)) == EntryHash;
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException)
        {
            return false;
        }
    }

    private static ModuleTestSelection? Select(
        IReadOnlyList<PlatformModuleDeclaration> declarations,
        string? name,
        string manifestPath,
        DateTimeOffset requestedAt,
        out string? refusal)
    {
        refusal = null;
        if (string.IsNullOrWhiteSpace(name))
        {
            refusal = "Select a named suite from the manifest's tests declarations using --profile.";
            return null;
        }

        const string sourceBindingRefusal = "The selected suite's source binding is unavailable. Validate the original manifest again.";
        List<ModuleTestSelection> matches = [];
        foreach (PlatformModuleDeclaration declaration in declarations)
        {
            if (!declaration.Declaration.TryGetProperty("tests", out JsonElement tests))
            {
                continue;
            }

            foreach (JsonElement test in tests.EnumerateArray().Where(test => test.GetProperty("name").GetString() == name))
            {
                if (declaration.SourceHash is null || declaration.SourceHash != TryHash(manifestPath))
                {
                    refusal = sourceBindingRefusal;
                    return null;
                }

                int seconds = test.GetProperty("executionTimeoutSeconds").GetInt32();
                DateTimeOffset expiry = requestedAt + TimeSpan.FromSeconds(seconds);
                DateTimeOffset credentialExpiry = DateTimeOffset.FromUnixTimeSeconds(expiry.ToUnixTimeSeconds() + (expiry.Ticks % TimeSpan.TicksPerSecond == 0 ? 0 : 1));
                string entry = test.GetProperty("entry").GetString()!;
                string root = ManifestPathValidator.FindRepositoryRoot(Path.GetFullPath(manifestPath));
                string? entryHash = TryHash(Path.Combine(root, entry));
                if (entryHash is null)
                {
                    refusal = sourceBindingRefusal;
                    return null;
                }

                matches.Add(new ModuleTestSelection(
                    declaration.Declaration.GetProperty("identity").GetProperty("moduleId").GetString()!,
                    name,
                    test.GetProperty("executor").GetString()!,
                    entry,
                    declaration.SourceHash,
                    entryHash,
                    seconds,
                    test.GetProperty("stopTimeoutSeconds").GetInt32(),
                    requestedAt,
                    expiry,
                    credentialExpiry,
                    test.GetProperty("mode").GetString()!)
                {
                    DaprRuntimeVersion = test.TryGetProperty("daprRuntimeVersion", out JsonElement runtime) ? runtime.GetString() : null,
                });
            }
        }

        refusal = matches.Count switch
        {
            0 => "The requested suite is missing from the manifest. Select a name declared in tests or declare an owner suite.",
            1 => null,
            _ => "The requested suite is ambiguous. Give each selected test declaration a unique name across the manifest.",
        };
        return matches.Count == 1 ? matches[0] : null;
    }

    private static string? TryHash(string path)
    {
        try
        {
            return Hash(path);
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException)
        {
            return null;
        }
    }

    private static string Hash(string path) => Convert.ToHexString(SHA256.HashData(File.ReadAllBytes(path)));
}
