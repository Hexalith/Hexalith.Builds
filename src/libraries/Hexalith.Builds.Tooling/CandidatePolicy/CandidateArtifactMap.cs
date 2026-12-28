// <copyright file="CandidateArtifactMap.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.CandidatePolicy;

using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;

using Hexalith.Builds.Tooling.Runtime;

/// <summary>The one run-owned package overlay and managed load observation directory.</summary>
/// <param name="DirectoryPath">Private runner workspace for the enrolled attempt.</param>
/// <param name="Owner">Candidate assembly prefix.</param>
/// <param name="Artifacts">Independent inventory, including released dependencies.</param>
public sealed record CandidateArtifactMap(string DirectoryPath, string Owner, IReadOnlyList<CandidateArtifact> Artifacts)
{
    /// <summary>Gets the binding of the authenticated active declaration and fixture to this attempt.</summary>
    [System.Text.Json.Serialization.JsonIgnore(Condition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingNull)]
    public string? DeclarationBinding { get; init; }

    /// <summary>Gets the attempt-specific notification channel.</summary>
    public string Pipe { get; init; } = Guid.NewGuid().ToString("N");

    /// <summary>Gets or initializes a value indicating whether to require process-bound entry and report measurements.</summary>
    internal bool CaptureEntries { get; init; }

    /// <summary>Gets or sets the listener held only by the runner.</summary>
    internal CandidateLoadObserver? Observer { get; set; }

    /// <summary>Gets archive identities measured during production, before consumer restore.</summary>
    internal Dictionary<string, string> Archives { get; } = [with(StringComparer.Ordinal)];

    /// <summary>Gets or sets the original approved invocation, unavailable to the child.</summary>
    internal JsonElement? DeclaredInputs { get; set; }

    /// <summary>Gets or sets the measured inventory and invocation before the first outcome.</summary>
    internal JsonElement? Observations { get; set; }

    /// <summary>Gets the runner-only capability for sending its first outcome to the controller.</summary>
    internal byte[]? CaptureKey { get; init; }

    /// <summary>Gets the exclusive package source configuration.</summary>
    internal string Config => Path.Combine(DirectoryPath, "NuGet.Config");

    /// <summary>Gets the fresh consumer cache.</summary>
    internal string Cache => Path.Combine(DirectoryPath, "packages");

    /// <summary>Gets the private Release feed.</summary>
    internal string Feed => Path.Combine(DirectoryPath, "feed");

    /// <summary>Hashes the producing decision, attempt, catalog and exact observations together.</summary>
    /// <param name="bindings">The terminal bindings.</param>
    /// <returns>A digest for independent retention by the trusted workflow.</returns>
    public static string EvidenceIdentity(JsonElement bindings)
        => "sha256:" + Convert.ToHexStringLower(SHA256.HashData(JsonSerializer.SerializeToUtf8Bytes(new
        {
            run = bindings.GetProperty("run"),
            decision = bindings.GetProperty("decision"),
            candidate = bindings.GetProperty("candidate"),
            catalog = bindings.GetProperty("environment").GetProperty("catalog"),
            artifacts = bindings.GetProperty("artifacts"),
        })));

    /// <summary>Binds private package hashes to the same parent handoff as the mapped services.</summary>
    /// <param name="plan">The runner-issued plan.</param>
    /// <param name="signingKey">The existing private AppHost handoff key.</param>
    internal void Seal(CompositionRunPlan plan, string signingKey)
    {
        byte[] body = JsonSerializer.SerializeToUtf8Bytes(new
        {
            purpose = "hexalith.candidate-packages.v1",
            plan.RunId,
            plan.AttemptId,
            plan.EnvironmentId,
            plan.PlatformActiveModule,
            plan.SourceMappingHash,
            plan.CompositionContentIdentity,
            plan.PlatformDeclarationHash,
            candidate = plan.CandidatePolicy!.Candidate,
            archives = Archives,
            expected = plan.CandidateExpected,
        });
        byte[] key = Convert.FromBase64String(signingKey);
        try
        {
            File.WriteAllBytes(Path.Combine(DirectoryPath, "handoff.json"), body);
            File.WriteAllBytes(Path.Combine(DirectoryPath, "handoff.mac"), HMACSHA256.HashData(key, body));
        }
        finally
        {
            CryptographicOperations.ZeroMemory(key);
        }
    }

    /// <summary>Checks whether the selected package must come from the candidate feed.</summary>
    /// <param name="id">NuGet package identity.</param>
    /// <returns>The enrolled package, if any.</returns>
    internal CandidateArtifact? Package(string id) => Artifacts.FirstOrDefault(spec => spec.Project is not null
        && spec.Kind is "contracts" or "server" or "extension" && spec.Id.Equals(id, StringComparison.OrdinalIgnoreCase));

    /// <summary>Identifies the sole released dependency of the privately built generic client.</summary>
    /// <param name="id">A requested package ID.</param>
    /// <returns>The independently enrolled released ABI, if applicable.</returns>
    internal CandidateArtifact? ClientAbi(string id) =>
        DeclarationBinding is not null && id.Equals("Hexalith.McpCli.Abstractions", StringComparison.OrdinalIgnoreCase)
            ? Artifacts.SingleOrDefault(a => a.Id == "Hexalith.McpCli.Abstractions" && a.Catalog?.ModuleId == "mcpcli" && a.Project is null)
            : null;

    /// <summary>Sets the same package and load inputs for the mapped processes.</summary>
    /// <param name="environment">The launch environment.</param>
    internal void Apply(Dictionary<string, string> environment)
    {
        environment["RestoreConfigFile"] = Config;
        environment["NUGET_PACKAGES"] = Cache;
        environment["RestorePackagesPath"] = Cache;
        environment["RestoreNoCache"] = "true";
        environment["DOTNET_STARTUP_HOOKS"] = typeof(CandidateArtifactMap).Assembly.Location;
        environment["HEXALITH_ARTIFACT_OBSERVATIONS"] = Pipe;
        environment["HEXALITH_ARTIFACT_CONSUMERS"] = string.Join(';', Artifacts.SelectMany(a => a.Consumers.Keys).Distinct(StringComparer.Ordinal));
        environment["HEXALITH_ARTIFACT_OWNER"] = Owner;
        environment["HEXALITH_CANDIDATE_SERVICES"] = string.Join(';', Artifacts.Where(a => a.Project is not null && a.Kind == "service").Select(a => a.Project));
        environment["HEXALITH_ARTIFACT_IDS"] = string.Join(';', Artifacts.Select(a => a.Id));
    }

    /// <summary>Collects observations without inferring any load from a build or a restore.</summary>
    /// <param name="expected">The runner-held Release inventory.</param>
    /// <param name="validate">Check the hash before returning the startup snapshot.</param>
    /// <returns>The v1 artifact binding.</returns>
    /// <exception cref="CandidatePolicyException">An observation is invalid or disagrees with the build.</exception>
    internal JsonElement Observe(JsonElement expected, bool validate = true)
    {
        List<object> loaded = [];
        foreach (string key in (Observer?.Loads ?? []).Order(StringComparer.Ordinal))
        {
            string[] parts = key.Split('+');
            string id = parts[0];
            CandidateArtifact? spec = Artifacts.FirstOrDefault(a => a.Id == id);
            if (loaded.Count >= 4096 || parts.Length != 3 || spec is null || !spec.Consumers.TryGetValue(parts[1], out string? kind)
                || parts[2].Length != 64 || !parts[2].All(char.IsAsciiHexDigitLower))
            {
                throw CandidatePolicyException.Artifact(id);
            }

            JsonElement item = expected.GetProperty("items").EnumerateArray().Single(row => row.GetProperty("artifactId").GetString() == id);
            string hash = "sha256:" + parts[2];
            if (validate && hash != item.GetProperty("contentIdentity").GetString())
            {
                throw CandidatePolicyException.Artifact(id);
            }

            loaded.Add(new { artifactId = id, moduleId = item.GetProperty("moduleId"), consumerId = parts[1], consumerKind = kind, contentIdentity = hash });
        }

        return JsonSerializer.SerializeToElement(new { expected, loaded = loaded.Count == 0 ? (object)new { state = "not-yet-populated" } : new { state = "populated", items = loaded } });
    }

    /// <summary>Rechecks the private and verified archives against the originals measured before restore.</summary>
    /// <param name="suite">Protected archive pins.</param>
    /// <param name="cancellationToken">Remaining inspection budget.</param>
    /// <returns>All consumed package hashes.</returns>
    /// <exception cref="CandidatePolicyException">An archive changed or disappeared.</exception>
    internal Dictionary<string, string> MeasureArchives(CandidateSuiteEnrollment suite, CancellationToken cancellationToken)
    {
        Dictionary<string, string> measured = [with(StringComparer.Ordinal)];
        foreach (CandidateArtifact item in Artifacts.Where(a => a.Catalog is not null || Package(a.Id) is not null))
        {
            string name = item.Id + "." + item.Version + ".nupkg";
            string path = item.Catalog is null ? Path.Combine(Feed, name) : Path.Combine(DirectoryPath, "verified", name.ToLowerInvariant());
            try
            {
                string hash = Convert.ToBase64String(CandidateSuite.HashFile(path, DirectoryPath, HashAlgorithmName.SHA512, cancellationToken));
                if (hash != (item.Catalog is null ? Archives : suite.ReleasedArchives).GetValueOrDefault(item.Id))
                {
                    throw CandidatePolicyException.Artifact(item.Id);
                }

                measured.Add(item.Id, hash);
            }
            catch (Exception exception) when (exception is IOException or UnauthorizedAccessException)
            {
                throw CandidatePolicyException.Artifact(item.Id);
            }
        }

        return measured;
    }

    /// <summary>Advances only the observations in the original in-memory descriptor.</summary>
    /// <param name="session">The actual owner session.</param>
    internal void Complete(CompositionRunSession session)
    {
        JsonElement bindings = session.EnvironmentBindings!.Value;
        JsonElement before = bindings.GetProperty("artifacts");
        JsonElement after = Observe(session.Plan.CandidateExpected!.Value, validate: false);
        JsonNode snapshot = JsonNode.Parse(bindings.GetRawText())!;
        snapshot["artifacts"] = JsonNode.Parse(after.GetRawText());
        session.EnvironmentBindings = JsonSerializer.SerializeToElement(snapshot);
        bool final = session.Plan.SelectedTests.Count == 0 || session.Plan.SelectedTest == session.Plan.SelectedTests[^1];
        CandidatePolicyValidator.ValidateArtifacts(session.Plan.CandidatePolicy!, before, after, final);
    }
}