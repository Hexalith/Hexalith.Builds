// <copyright file="SelectedRoutingCatalogSnapshot.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.Runtime;

using System.Collections.Frozen;
using System.Collections.ObjectModel;
using System.Text.Json;

/// <summary>Holds bounded public routing observations before a native child can change its workspace.</summary>
internal static class SelectedRoutingCatalogSnapshot
{
    /// <summary>The per-file limit permits a 4 MiB canonical body plus public proof wrapper.</summary>
    public const int MaximumFileBytes = 8 * 1024 * 1024;

    /// <summary>The bundle limit includes catalogs, reader assets and at most 64 host readbacks.</summary>
    public const int MaximumBundleBytes = 32 * 1024 * 1024;

    /// <summary>Gets an empty immutable routing-catalog snapshot.</summary>
    internal static IReadOnlyDictionary<string, byte[]> Empty { get; } = new Dictionary<string, byte[]>(StringComparer.Ordinal).ToFrozenDictionary(StringComparer.Ordinal);

    /// <summary>Returns the original bounded image observations before the suite ran.</summary>
    /// <param name="snapshot">Runner-held routing files.</param>
    /// <returns>Platform image observations, when available.</returns>
    internal static byte[]? Images(IReadOnlyDictionary<string, byte[]> snapshot) =>
        (snapshot is OwnerSnapshot owner ? owner.AllFiles : snapshot).GetValueOrDefault("released-images.json");

    /// <summary>Captures only the catalog instance named by the validated descriptor and original run plan.</summary>
    /// <param name="plan">The original ready run.</param>
    /// <param name="descriptorSnapshot">The descriptor bytes validated before child launch.</param>
    /// <param name="cancellationToken">The existing execution cancellation.</param>
    /// <param name="required">Whether successful owner preparation requires these public proofs.</param>
    /// <param name="knownCredentials">Every already-collected private handoff value, excluded from decoded retained keys and strings.</param>
    /// <param name="attached">The issued attached identity, when validating an attached descriptor over the owner snapshot.</param>
    /// <returns>Credential-free held bytes; empty when the owner does not require routing observations.</returns>
    /// <exception cref="InvalidDataException">The identity, ownership, bounds or retained content cannot be verified.</exception>
    internal static async Task<IReadOnlyDictionary<string, byte[]>> ReadAsync(CompositionRunPlan plan, byte[] descriptorSnapshot, CancellationToken cancellationToken, bool required = false, IReadOnlyList<string>? knownCredentials = null, AttachedSuiteIdentity? attached = null)
    {
        try
        {
            return await ReadCoreAsync(plan, descriptorSnapshot, required, knownCredentials ?? [], attached, cancellationToken).ConfigureAwait(false);
        }
        catch (Exception exception) when (exception is KeyNotFoundException or InvalidOperationException or FormatException)
        {
            throw new InvalidDataException("Routing observations have missing or incorrectly typed fields.", exception);
        }
    }

    /// <summary>Captures the owner's immutable routing observations once from the ready run before admitting attachments.</summary>
    /// <param name="plan">The original ready run.</param>
    /// <param name="cancellationToken">The supervisor start cancellation.</param>
    /// <param name="required">Whether successful owner preparation requires these public proofs.</param>
    /// <param name="knownCredentials">Every already-collected private handoff value, excluded from decoded retained keys and strings.</param>
    /// <returns>Credential-free held bytes; empty when the owner does not require routing observations.</returns>
    /// <exception cref="InvalidDataException">The identity, ownership, bounds or retained content cannot be verified.</exception>
    internal static async Task<IReadOnlyDictionary<string, byte[]>> ReadOwnerAsync(CompositionRunPlan plan, CancellationToken cancellationToken, bool required = false, IReadOnlyList<string>? knownCredentials = null)
    {
        ArgumentNullException.ThrowIfNull(plan);
        try
        {
            return await ReadOwnerCoreAsync(plan, required, knownCredentials ?? [], cancellationToken).ConfigureAwait(false);
        }
        catch (Exception exception) when (exception is KeyNotFoundException or InvalidOperationException or FormatException)
        {
            throw new InvalidDataException("Routing observations have missing or incorrectly typed fields.", exception);
        }
    }

    /// <summary>Validates that an attached descriptor matches the ready owner plan and captured owner routing baseline.</summary>
    /// <param name="plan">The original ready run.</param>
    /// <param name="descriptorSnapshot">The descriptor bytes validated before child launch.</param>
    /// <param name="snapshot">The owner routing baseline captured before admitting attachments.</param>
    /// <param name="attached">The issued attached identity.</param>
    /// <exception cref="InvalidDataException">The descriptor identity or catalog commit does not match the owner baseline.</exception>
    internal static void ValidateDescriptorForSnapshot(CompositionRunPlan plan, byte[] descriptorSnapshot, IReadOnlyDictionary<string, byte[]> snapshot, AttachedSuiteIdentity? attached)
    {
        ArgumentNullException.ThrowIfNull(plan);
        ArgumentNullException.ThrowIfNull(descriptorSnapshot);
        ArgumentNullException.ThrowIfNull(snapshot);
        try
        {
            string instance = plan.EnvironmentId + "-catalog";
            string catalogCommit = ValidateDescriptorIdentity(plan, descriptorSnapshot, instance, attached);
            if (!snapshot.TryGetValue("catalog-versions.json", out byte[]? versionsBytes))
            {
                throw new InvalidDataException("Owner routing baseline is missing verified catalog version metadata.");
            }

            using JsonDocument versions = JsonDocument.Parse(versionsBytes);
            if (versions.RootElement.GetProperty("CatalogCommit").GetString() != catalogCommit)
            {
                throw new InvalidDataException("Routing source metadata differs from the validated Builds catalog commit.");
            }
        }
        catch (Exception exception) when (exception is KeyNotFoundException or InvalidOperationException or FormatException)
        {
            throw new InvalidDataException("Routing observations have missing or incorrectly typed fields.", exception);
        }
    }

    /// <summary>Re-verifies that on-disk owner routing proofs still match the owner baseline snapshot byte-for-byte.</summary>
    /// <param name="plan">The original ready run.</param>
    /// <param name="snapshot">The bounded routing proof bytes captured for the owner baseline.</param>
    /// <param name="cancellationToken">The bounded verification cancellation.</param>
    /// <returns>A task that completes when every captured proof file and catalog directory entry remains unchanged.</returns>
    /// <exception cref="InvalidDataException">Any proof file was modified, removed, added, replaced by a link or non-regular entry, or became unreadable.</exception>
    internal static async Task VerifyUnchangedAsync(CompositionRunPlan plan, IReadOnlyDictionary<string, byte[]> snapshot, CancellationToken cancellationToken)
    {
        ArgumentNullException.ThrowIfNull(plan);
        ArgumentNullException.ThrowIfNull(snapshot);
        if (snapshot.Count == 0)
        {
            return;
        }

        try
        {
            await VerifyUnchangedCoreAsync(plan, snapshot is OwnerSnapshot owner ? owner.AllFiles : snapshot, cancellationToken).ConfigureAwait(false);
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException or NotSupportedException)
        {
            throw new InvalidDataException("Owner routing observations could not be verified against the owner baseline.", exception);
        }
    }

    private static async Task VerifyUnchangedCoreAsync(CompositionRunPlan plan, IReadOnlyDictionary<string, byte[]> snapshot, CancellationToken cancellationToken)
    {
        cancellationToken.ThrowIfCancellationRequested();
        string instance = plan.EnvironmentId + "-catalog";
        string directory = Path.Combine(plan.Workspace, "platform-components", instance);
        if (!CompositionRunPlanFactory.IsRunId(plan.EnvironmentId)
            || !Directory.Exists(directory)
            || !SelectedNativeTestReport.IsOwnedParent(Path.Combine(directory, "catalog.json"), plan.Workspace))
        {
            throw new InvalidDataException("Owner routing observations are missing or outside the owned link-free workspace.");
        }

        HashSet<string> expectedDirectoryEntries = new(snapshot.Keys.Where(name => !IsWorkspaceLevelProof(name)), StringComparer.Ordinal);
        string[] actualDirectoryEntries = [.. Directory.EnumerateFileSystemEntries(directory).Take(expectedDirectoryEntries.Count + 1)];
        if (actualDirectoryEntries.Length != expectedDirectoryEntries.Count
            || actualDirectoryEntries.Any(entry => !expectedDirectoryEntries.Contains(Path.GetFileName(entry))))
        {
            throw new InvalidDataException("Owner routing observations contain unexpected, added, or missing files.");
        }

        byte[] trailing = new byte[1];
        foreach (KeyValuePair<string, byte[]> entry in snapshot)
        {
            cancellationToken.ThrowIfCancellationRequested();
            if (!IsSafeProofKey(entry.Key))
            {
                throw new InvalidDataException("Owner routing observation identity is invalid.");
            }

            string source = ResolveProofPath(plan.Workspace, directory, entry.Key);
            if (!SelectedNativeTestReport.IsOwnedRegularPath(source, plan.Workspace))
            {
                throw new InvalidDataException("Owner routing observations must remain regular files inside the owned workspace.");
            }

            FileStream stream = SelectedNativeTestReport.OpenWithoutBlocking(source);
            await using (stream.ConfigureAwait(false))
            {
                byte[] expected = entry.Value;
                if (expected.Length > MaximumFileBytes || !stream.CanSeek || stream.Length != expected.Length)
                {
                    throw new InvalidDataException("Owner routing observations no longer match the owner baseline.");
                }

                byte[] actual = new byte[expected.Length];
                await stream.ReadExactlyAsync(actual, cancellationToken).ConfigureAwait(false);
                if (!actual.AsSpan().SequenceEqual(expected)
                    || await stream.ReadAsync(trailing, cancellationToken).ConfigureAwait(false) != 0)
                {
                    throw new InvalidDataException("Owner routing observations no longer match the owner baseline.");
                }
            }
        }
    }

    private static bool IsWorkspaceLevelProof(string name) =>
        name is "mapping.json" or "catalog-versions.json" or "reader-assets.json";

    private static bool IsSafeProofKey(string name) =>
        !string.IsNullOrEmpty(name)
        && name is not "." and not ".."
        && !name.Contains(Path.DirectorySeparatorChar, StringComparison.Ordinal)
        && !name.Contains(Path.AltDirectorySeparatorChar, StringComparison.Ordinal);

    private static string ResolveProofPath(string workspace, string directory, string name) => name switch
    {
        "mapping.json" => Path.Combine(workspace, "source-mapping", "mapping.json"),
        "catalog-versions.json" => Path.Combine(workspace, "source-mapping", "catalog-versions.json"),
        "reader-assets.json" => Path.Combine(workspace, "platform-components", "catalog-reader", "obj", "project.assets.json"),
        _ => Path.Combine(directory, name),
    };

    /// <summary>Reads the bounded public proof fields; structural JSON failures are normalized by the caller.</summary>
    /// <param name="plan">The original ready run.</param>
    /// <param name="descriptorSnapshot">The validated descriptor bytes.</param>
    /// <param name="required">Whether owner preparation requires routing proofs.</param>
    /// <param name="knownCredentials">The complete private handoff values.</param>
    /// <param name="attached">The optional attached identity bound to the original owner.</param>
    /// <param name="cancellationToken">The existing execution cancellation.</param>
    /// <returns>The held credential-free observations.</returns>
    /// <exception cref="InvalidDataException">The proof identity, bounds or contents are invalid.</exception>
    private static Task<IReadOnlyDictionary<string, byte[]>> ReadCoreAsync(CompositionRunPlan plan, byte[] descriptorSnapshot, bool required, IReadOnlyList<string> knownCredentials, AttachedSuiteIdentity? attached, CancellationToken cancellationToken)
    {
        if (!required)
        {
            return Task.FromResult(Empty);
        }

        string instance = plan.EnvironmentId + "-catalog";
        string directory = Path.Combine(plan.Workspace, "platform-components", instance);
        ValidateCatalogDirectory(plan, directory);
        string catalogCommit = ValidateDescriptorIdentity(plan, descriptorSnapshot, instance, attached);
        return ReadCatalogInputsAsync(plan, directory, catalogCommit, knownCredentials, cancellationToken);
    }

    private static Task<IReadOnlyDictionary<string, byte[]>> ReadOwnerCoreAsync(CompositionRunPlan plan, bool required, IReadOnlyList<string> knownCredentials, CancellationToken cancellationToken)
    {
        if (!required)
        {
            return Task.FromResult(Empty);
        }

        if (!CompositionRunPlanFactory.IsRunId(plan.EnvironmentId))
        {
            throw new InvalidDataException("Routing observations differ from the validated descriptor instance.");
        }

        string catalogCommit = plan.SourceMapping?.EffectiveCatalogCommit is { Length: > 0 } commit
            ? commit
            : throw new InvalidDataException("Routing source metadata differs from the validated Builds catalog commit.");
        string directory = Path.Combine(plan.Workspace, "platform-components", plan.EnvironmentId + "-catalog");
        ValidateCatalogDirectory(plan, directory);
        return ReadCatalogInputsAsync(plan, directory, catalogCommit, knownCredentials, cancellationToken);
    }

    private static async Task<IReadOnlyDictionary<string, byte[]>> ReadCatalogInputsAsync(CompositionRunPlan plan, string directory, string catalogCommit, IReadOnlyList<string> knownCredentials, CancellationToken cancellationToken)
    {
        List<(string Source, string Name)> inputs = CollectInputs(plan.Workspace, directory, out int readbackCount);
        int retainedCount = inputs.Count;
        AddPlatformObservations(directory, inputs);
        Dictionary<string, byte[]> result = await ReadInputsAsync(plan.Workspace, inputs, catalogCommit, knownCredentials, cancellationToken).ConfigureAwait(false);
        ValidateHostInventory(plan, result, readbackCount);
        ValidatePreparation(plan, result);
        FrozenDictionary<string, byte[]> all = result.ToFrozenDictionary(StringComparer.Ordinal);
        return inputs.Count == retainedCount
            ? all
            : new OwnerSnapshot(inputs.Take(retainedCount).ToFrozenDictionary(input => input.Name, input => all[input.Name], StringComparer.Ordinal), all);
    }

    /// <summary>Includes Platform preparation receipts in drift checks without expanding the public archive.</summary>
    /// <param name="directory">The owned catalog instance directory.</param>
    /// <param name="inputs">The original public proofs, followed by any additional observations.</param>
    private static void AddPlatformObservations(string directory, List<(string Source, string Name)> inputs)
    {
        foreach (string name in new[] { "native-scope.json", "preparation-progress.json", "current-reader-receipt.json", "current-owner-observation.json", "released-images.json" })
        {
            IncludeIfPresent(name);
        }

        // Only the validated host inventory can contribute observation and readiness files.
        foreach (string readback in inputs.Select(input => input.Name).Where(name => name.EndsWith(".committed.json", StringComparison.Ordinal)).ToArray())
        {
            string host = readback[..^".committed.json".Length];
            IncludeIfPresent(host + ".observation.json");
            IncludeIfPresent(host + ".ready.json");
        }

        void IncludeIfPresent(string name)
        {
            string path = Path.Combine(directory, name);
            if (File.Exists(path))
            {
                inputs.Add((path, name));
            }
        }
    }

    private static void ValidateCatalogDirectory(CompositionRunPlan plan, string directory)
    {
        if (!Directory.Exists(directory))
        {
            throw new InvalidDataException("A Platform native composition requires its routing observations.");
        }

        if (!SelectedNativeTestReport.IsOwnedRegularPath(Path.Combine(directory, "catalog.json"), plan.Workspace))
        {
            throw new InvalidDataException("The descriptor catalog must be a regular file inside its owned workspace.");
        }
    }

    private static string ValidateDescriptorIdentity(CompositionRunPlan plan, byte[] descriptorSnapshot, string instance, AttachedSuiteIdentity? attached)
    {
        using JsonDocument descriptor = JsonDocument.Parse(descriptorSnapshot);
        JsonElement bindings = descriptor.RootElement.GetProperty("bindings");
        JsonElement catalog = bindings.GetProperty("environment").GetProperty("catalog");
        JsonElement run = bindings.GetProperty("run");
        bool different = run.GetProperty("ownerRunId").GetString() != plan.RunId
            || run.GetProperty("runId").GetString() != (attached?.RunId ?? plan.RunId)
            || run.GetProperty("role").GetString() != (attached is null ? "owner" : "attached")
            || (attached is not null && (attached.Hold.OwnerRunId != plan.RunId || attached.Hold.EnvironmentId != plan.EnvironmentId))
            || run.GetProperty("environmentId").GetString() != plan.EnvironmentId
            || catalog.GetProperty("instanceId").GetString() != instance || !CompositionRunPlanFactory.IsRunId(plan.EnvironmentId);
        return different
            ? throw new InvalidDataException("Routing observations differ from the validated descriptor instance.")
            : catalog.GetProperty("commit").GetString()!;
    }

    private static List<(string Source, string Name)> CollectInputs(string workspace, string directory, out int readbackCount)
    {
        List<(string Source, string Name)> inputs = [];
        foreach (string name in new[] { "catalog.json", "receipt.json", "activation.json", "metadata-http.json", "preparation.json", "selected-closure.json" })
        {
            inputs.Add((Path.Combine(directory, name), name));
        }

        string[] readbacks = [.. Directory.EnumerateFiles(directory, "*.committed.json", SearchOption.TopDirectoryOnly).Take(65)];
        readbackCount = readbacks.Length;
        if (readbackCount > 64)
        {
            throw new InvalidDataException("Routing observations exceed the bounded host inventory.");
        }

        foreach (string path in readbacks)
        {
            string name = Path.GetFileName(path);
            string host = name[..^".committed.json".Length];
            if (host.Length is < 1 or > 128 || !char.IsAsciiLetterOrDigit(host[0])
                || host.Any(character => !char.IsAsciiLetterOrDigit(character) && character is not '.' and not '-' and not '_'))
            {
                throw new InvalidDataException("Routing readback file identity is invalid.");
            }

            inputs.Add((path, name));
        }

        inputs.Add((Path.Combine(workspace, "source-mapping", "mapping.json"), "mapping.json"));
        inputs.Add((Path.Combine(workspace, "source-mapping", "catalog-versions.json"), "catalog-versions.json"));
        inputs.Add((Path.Combine(workspace, "platform-components", "catalog-reader", "obj", "project.assets.json"), "reader-assets.json"));
        return inputs;
    }

    private static async Task<Dictionary<string, byte[]>> ReadInputsAsync(string workspace, List<(string Source, string Name)> inputs, string catalogCommit, IReadOnlyList<string> knownCredentials, CancellationToken cancellationToken)
    {
        Dictionary<string, byte[]> result = [with(StringComparer.Ordinal)];
        int total = 0;
        foreach ((string source, string name) in inputs)
        {
            cancellationToken.ThrowIfCancellationRequested();
            if (!SelectedNativeTestReport.IsOwnedRegularPath(source, workspace))
            {
                throw new InvalidDataException("Routing observations must be regular files inside the owned workspace.");
            }

            FileStream stream = SelectedNativeTestReport.OpenWithoutBlocking(source);
            await using (stream.ConfigureAwait(false))
            {
                long length = stream.CanSeek ? stream.Length : 0;
                if (length is <= 0 or > MaximumFileBytes || total + length > MaximumBundleBytes)
                {
                    throw new InvalidDataException("Routing observations exceed the bounded snapshot contract.");
                }

                byte[] bytes = new byte[(int)length];
                await stream.ReadExactlyAsync(bytes, cancellationToken).ConfigureAwait(false);
                using JsonDocument document = JsonDocument.Parse(bytes);
                if (name == "catalog-versions.json" && document.RootElement.GetProperty("CatalogCommit").GetString() != catalogCommit)
                {
                    throw new InvalidDataException("Routing source metadata differs from the validated Builds catalog commit.");
                }

                if (!SelectedMetadataSafety.IsSafe(document.RootElement) || ContainsCredentialField(document.RootElement)
                    || ContainsKnownCredential(document.RootElement, knownCredentials))
                {
                    throw new InvalidDataException("Routing observations contain prohibited retained material.");
                }

                total += bytes.Length;
                result.Add(name, bytes);
            }
        }

        return result;
    }

    private static void ValidateHostInventory(CompositionRunPlan plan, Dictionary<string, byte[]> result, int readbackCount)
    {
        using JsonDocument closure = JsonDocument.Parse(result["selected-closure.json"]);
        JsonElement[] hosts = [.. closure.RootElement.GetProperty("hosts").EnumerateArray()];
        string[] requiredHosts = [.. hosts.Select(host => host.GetProperty("ResourceId").GetString()!)];
        if (closure.RootElement.GetProperty("RunId").GetString() != plan.RunId || requiredHosts.Length is < 1 or > 64
            || requiredHosts.Distinct(StringComparer.Ordinal).Count() != requiredHosts.Length
            || requiredHosts.Any(host => !result.ContainsKey(host + ".committed.json")) || readbackCount != requiredHosts.Length)
        {
            throw new InvalidDataException("Routing readbacks differ from the selected run host inventory.");
        }
    }

    private static void ValidatePreparation(CompositionRunPlan plan, Dictionary<string, byte[]> result)
    {
        using JsonDocument preparation = JsonDocument.Parse(result["preparation.json"]);
        using JsonDocument metadata = JsonDocument.Parse(result["metadata-http.json"]);
        if (preparation.RootElement.GetProperty("RunId").GetString() != plan.RunId
            || !preparation.RootElement.GetProperty("routingCatalogMetadataObserved").GetBoolean()
            || metadata.RootElement.GetProperty("status").GetInt32() != 200
            || metadata.RootElement.GetProperty("method").GetString() != "GET"
            || metadata.RootElement.GetProperty("path").GetString() != "/api/v1/routing/catalog")
        {
            throw new InvalidDataException("Routing native preparation and public metadata observations must have succeeded.");
        }
    }

    private static bool ContainsKnownCredential(JsonElement value, IReadOnlyList<string> knownCredentials) => value.ValueKind switch
    {
        JsonValueKind.Object => value.EnumerateObject().Any(property => ContainsKnownValue(property.Name, knownCredentials)
            || ContainsKnownCredential(property.Value, knownCredentials)),
        JsonValueKind.Array => value.EnumerateArray().Any(item => ContainsKnownCredential(item, knownCredentials)),
        JsonValueKind.String => ContainsKnownValue(value.GetString()!, knownCredentials),
        JsonValueKind.Number or JsonValueKind.True or JsonValueKind.False or JsonValueKind.Null or JsonValueKind.Undefined => false,
        _ => false,
    };

    private static bool ContainsKnownValue(string value, IReadOnlyList<string> knownCredentials) =>
        knownCredentials.Any(secret => !string.IsNullOrEmpty(secret) && value.Contains(secret, StringComparison.Ordinal));

    private static bool ContainsCredentialField(JsonElement value, bool schema = false, bool properties = false) => value.ValueKind switch
    {
        JsonValueKind.Object => value.EnumerateObject().Any(property =>
            (CredentialName(property.Name) && HasMaterial(property.Value)
                && !(properties && property.Value.ValueKind is JsonValueKind.Object or JsonValueKind.True or JsonValueKind.False))
            || ContainsCredentialField(
                property.Value,
                schema || property.Name is "requestSchema" or "resultSchema",
                (schema || property.Name is "requestSchema" or "resultSchema") && property.Name == "properties")),
        JsonValueKind.Array => value.EnumerateArray().Any(item => ContainsCredentialField(item, schema)),
        JsonValueKind.String or JsonValueKind.Number or JsonValueKind.True or JsonValueKind.False or JsonValueKind.Null or JsonValueKind.Undefined => false,
        _ => false,
    };

    private static bool CredentialName(string name) => string.Concat(name.Where(char.IsLetterOrDigit)).ToUpperInvariant() is
        "TOKEN" or "ACCESSTOKEN" or "REFRESHTOKEN" or "PASSWORD" or "PASSWD" or "PWD" or "SECRET"
        or "CLIENTSECRET" or "APIKEY" or "PRIVATEKEY" or "SIGNINGKEY" or "DAPRAPITOKEN" or "APPAPITOKEN";

    private static bool HasMaterial(JsonElement value) => value.ValueKind switch
    {
        JsonValueKind.String => !string.IsNullOrEmpty(value.GetString()),
        JsonValueKind.Object => value.EnumerateObject().Any(),
        JsonValueKind.Array => value.GetArrayLength() != 0,
        JsonValueKind.Null or JsonValueKind.Undefined => false,
        JsonValueKind.Number or JsonValueKind.True or JsonValueKind.False => true,
        _ => true,
    };

    private sealed class OwnerSnapshot(FrozenDictionary<string, byte[]> retained, FrozenDictionary<string, byte[]> allFiles)
        : ReadOnlyDictionary<string, byte[]>(retained)
    {
        internal FrozenDictionary<string, byte[]> AllFiles { get; } = allFiles;
    }
}