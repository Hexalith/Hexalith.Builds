// <copyright file="CandidateObservation.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.CandidatePolicy;

using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;

using Hexalith.Builds.Tooling.Runtime;

/// <summary>Authenticates originals held by the runner and retained by the separate workflow controller.</summary>
internal static class CandidateObservation
{
    private const string _unavailable = "candidate-observation-authentication-unavailable";

    /// <summary>Records only inspected observations from the measured native child.</summary>
    /// <param name="session">Live session.</param>
    /// <param name="descriptor">Original handoff.</param>
    /// <param name="outcomes">Inspected test outcomes.</param>
    /// <param name="pid">Launched process.</param>
    /// <param name="report">Sanitized report.</param>
    /// <param name="routing">Original catalog snapshot.</param>
    /// <param name="cancellationToken">Existing inspection deadline.</param>
    /// <exception cref="CandidatePolicyException">Inconsistent observation.</exception>
    internal static void Complete(CompositionRunSession session, byte[] descriptor, IReadOnlyDictionary<string, string> outcomes, int pid, byte[] report, IReadOnlyDictionary<string, byte[]> routing, CancellationToken cancellationToken)
    {
        CompositionRunPlan plan = session.Plan;
        CandidateArtifactMap map = plan.SourceMapping!.Candidate!;
        CandidateSuiteEnrollment suite = plan.CandidatePolicy!.Suite!;
        CandidateLoadObserver observer = map.Observer!;
        JsonElement original = CandidateGateClient.Parse(descriptor).GetProperty("bindings");
        string test = Path.GetFileNameWithoutExtension(plan.SelectedTest!.Entry);
        Dictionary<string, string> entries = observer.Entries(pid, test);
        observer.VerifyHost(session.AppHost.Id, "Hexalith.Builds.Module.AppHost");
        CandidateSuite.RequireEnvironment(suite, original);
        JsonElement executed = CandidateSuite.Measure(plan, observer.Invocation, cancellationToken);
        if (!JsonElement.DeepEquals(map.DeclaredInputs!.Value, executed))
        {
            throw new CandidatePolicyException("candidate-invocation-mismatch");
        }

        JsonElement actual = CandidateSuite.Declare(suite, original, executed);
        JsonNode terminal = JsonNode.Parse(session.EnvironmentBindings!.Value.GetRawText())!;
        terminal["suite"]!["completion"] = JsonNode.Parse(CandidateSuite.Completion(actual, outcomes).GetRawText());
        session.EnvironmentBindings = JsonSerializer.SerializeToElement(terminal);
        JsonElement images = CandidateGateClient.Parse(SelectedRoutingCatalogSnapshot.Images(routing) ?? throw new CandidatePolicyException("dependency-image-proof-required"));
        JsonElement producer = Producer(session.EnvironmentBindings.Value, map.MeasureArchives(suite, cancellationToken), entries, images);
        CheckInventory(plan.CandidatePolicy, session.EnvironmentBindings.Value, producer, executed);
        map.Observations = JsonSerializer.SerializeToElement(new
        {
            original,
            executed,
            producer,
            reportIdentity = "sha256:" + Convert.ToHexStringLower(SHA256.HashData(report)),
        });
    }

    /// <summary>Creates the existing producer receipt plus its measured package, entry and image records.</summary>
    /// <param name="bindings">Observed bindings.</param>
    /// <param name="archives">Package identities.</param>
    /// <param name="entries">Entry hashes.</param>
    /// <param name="images">Image observations.</param>
    /// <returns>Producer receipt.</returns>
    internal static JsonElement Producer(JsonElement bindings, IReadOnlyDictionary<string, string> archives, IReadOnlyDictionary<string, string> entries, JsonElement images)
        => JsonSerializer.SerializeToElement(new
        {
            artifactEvidenceIdentity = CandidateArtifactMap.EvidenceIdentity(bindings),
            artifactContentIdentities = bindings.GetProperty("artifacts").GetProperty("expected").GetProperty("items").EnumerateArray()
                .ToDictionary(row => S(row, "artifactId"), row => S(row, "contentIdentity"), StringComparer.Ordinal),
            archives,
            entries,
            images,
        });

    /// <summary>Authenticates the first terminal snapshot with a per-invocation capability.</summary>
    /// <param name="key">Controller capability.</param>
    /// <param name="observations">Runner observations.</param>
    /// <param name="bindings">Terminal snapshot.</param>
    /// <param name="terminal">First outcome.</param>
    /// <returns>Authenticated capture.</returns>
    internal static byte[] Seal(byte[] key, JsonElement observations, JsonElement bindings, JsonElement terminal)
    {
        byte[] body = JsonSerializer.SerializeToUtf8Bytes(new { purpose = "hexalith.candidate-observations.v1", observations, bindings, terminal });
        return JsonSerializer.SerializeToUtf8Bytes(new { body, mac = HMACSHA256.HashData(key, body) });
    }

    /// <summary>Rechecks the independently fetched original after authentication of the three tool authorities.</summary>
    /// <param name="gate">Independent transport.</param>
    /// <param name="authority">Authenticated attempt.</param>
    /// <param name="descriptor">Presented descriptor.</param>
    /// <param name="result">Presented result.</param>
    /// <exception cref="CandidatePolicyException">Missing, foreign or altered observation.</exception>
    internal static void Verify(CandidateGateClient gate, CandidatePolicyBinding authority, JsonElement descriptor, JsonElement result)
    {
        try
        {
            (byte[] key, byte[] envelope) = gate.ReadCapture?.Invoke() ?? throw new CandidatePolicyException(_unavailable);
            JsonElement sealedRecord = CandidateGateClient.Parse(envelope);
            byte[] body = sealedRecord.GetProperty("body").GetBytesFromBase64();
            if (key.Length != 32 || !CryptographicOperations.FixedTimeEquals(HMACSHA256.HashData(key, body), sealedRecord.GetProperty("mac").GetBytesFromBase64()))
            {
                throw new CandidatePolicyException(_unavailable);
            }

            JsonElement record = CandidateGateClient.Parse(body);
            JsonElement observations = record.GetProperty("observations");
            JsonElement original = observations.GetProperty("original");
            JsonElement producer = observations.GetProperty("producer");
            JsonElement bindings = result.GetProperty("bindings");
            JsonElement expected = record.GetProperty("bindings");
            if (S(record, "purpose") != "hexalith.candidate-observations.v1" || !JsonElement.DeepEquals(record.GetProperty("terminal"), result.GetProperty("terminal"))
                || !JsonElement.DeepEquals(original, descriptor.GetProperty("bindings")) || !JsonElement.DeepEquals(expected, bindings)
                || result.GetProperty("diagnostics").EnumerateArray().Count(d => S(d, "id") == "native-report" && S(d, "contentIdentity") == S(observations, "reportIdentity")) != 1)
            {
                throw new CandidatePolicyException("candidate-original-mismatch");
            }

            JsonElement inputs = observations.GetProperty("executed");
            CheckInventory(authority, bindings, producer, inputs);
            JsonElement declared = CandidateSuite.Declare(authority.Suite!, original, inputs);
            if (!JsonElement.DeepEquals(declared, original.GetProperty("suite").GetProperty("declared"))
                || S(original.GetProperty("suite").GetProperty("completion"), "state") != "not-yet-populated")
            {
                throw new CandidatePolicyException("candidate-suite-enrollment-mismatch");
            }

            if (S(producer, "artifactEvidenceIdentity") != gate.ArtifactEvidenceIdentity
                || !JsonElement.DeepEquals(producer.GetProperty("artifactContentIdentities"), JsonSerializer.SerializeToElement(gate.ArtifactContentIdentities)))
            {
                throw new CandidatePolicyException("candidate-producer-proof-required");
            }
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException or InvalidOperationException or KeyNotFoundException
            or FormatException or ArgumentException or JsonException or NullReferenceException)
        {
            throw new CandidatePolicyException(_unavailable);
        }
    }

    private static void CheckInventory(CandidatePolicyBinding authority, JsonElement bindings, JsonElement producer, JsonElement inputs)
    {
        CandidateSuiteEnrollment suite = authority.Suite ?? throw new CandidatePolicyException("candidate-suite-enrollment-required");
        string project = S(suite.Profile, "entry");
        string test = Path.GetFileNameWithoutExtension(project);
        CandidateSuite.Require(suite, new(S(authority.Candidate, "moduleId"), S(suite.Profile, "name"), "mtp", project, S(inputs, "manifestSha256"), S(inputs, "projectSha256"), suite.Profile.GetProperty("executionTimeoutSeconds").GetInt32(), suite.Profile.GetProperty("stopTimeoutSeconds").GetInt32(), default, default, default, "package"));
        CandidateSuite.RequireEnvironment(suite, bindings);
        if (S(authority.Candidate, "moduleId") == "memories")
        {
            MemoriesCandidate.RequireInventory(authority.Artifacts!);
        }

        if (suite.EntryIdentities.GetValueOrDefault(test) != "sha256:" + S(inputs, "entrySha256")
            || S(inputs, "runtimeConfigSha256") != suite.RuntimeConfigSha256 || S(inputs, "depsSha256") != suite.DepsSha256)
        {
            throw CandidatePolicyException.Artifact(test);
        }

        string[] argv = [.. inputs.GetProperty("argv").EnumerateArray().Select(a => a.GetString()!)];
        if (argv is not ["dotnet", var dll, "--results-directory", var results, "--report-xunit-trx", "--report-xunit-trx-filename", "native.trx"]
            || !Path.IsPathFullyQualified(results) || Path.GetFileName(results) != "native-tests"
            || dll != Path.Combine(Path.GetDirectoryName(results)!, "candidate", "release", "bin", test, "release", test + ".dll")
            || !JsonElement.DeepEquals(inputs.GetProperty("sources"), JsonSerializer.SerializeToElement(suite.Sources)))
        {
            throw new CandidatePolicyException("candidate-invocation-mismatch");
        }

        Dictionary<string, string> content = producer.GetProperty("artifactContentIdentities").Deserialize<Dictionary<string, string>>()!;
        Dictionary<string, string> archives = producer.GetProperty("archives").Deserialize<Dictionary<string, string>>()!;
        Dictionary<string, string> entries = producer.GetProperty("entries").Deserialize<Dictionary<string, string>>()!;
        HashSet<string> expected = [with(StringComparer.OrdinalIgnoreCase)];
        HashSet<string> consumers = [with(StringComparer.Ordinal)];
        HashSet<string> released = new(suite.ReleasedArchives.Keys, StringComparer.Ordinal);
        foreach (CandidateArtifact artifact in authority.Artifacts!)
        {
            string id = artifact.Id;
            if (!expected.Add(id) || (artifact.Project is null) != (artifact.Catalog is not null)
                || (artifact.Kind == "test" && (id != test || artifact.Project != project || content[id] != "sha256:" + S(inputs, "entrySha256")))
                || (artifact.Catalog is not null && !released.Remove(id)))
            {
                throw CandidatePolicyException.Artifact(id);
            }

            bool packaged = artifact.Catalog is not null || artifact.Kind is "contracts" or "server" or "extension";
            if (packaged && (!archives.Remove(id, out string? archive) || !IsArchive(archive)
                || (artifact.Catalog is not null && archive != suite.ReleasedArchives[id])))
            {
                throw CandidatePolicyException.Artifact(id);
            }

            foreach ((string entry, string role) in artifact.Consumers)
            {
                _ = consumers.Add(entry);
                bool client = entry == "Hexalith.McpCli";
                bool native = entry == test;
                if (role == "mcpcli" != client || role == "tests" != native)
                {
                    throw CandidatePolicyException.Artifact(id);
                }

                if (!entries.TryGetValue(entry, out string? hash) || hash != (content.GetValueOrDefault(entry) ?? suite.EntryIdentities.GetValueOrDefault(entry))
                    || !IsDigest(hash))
                {
                    throw CandidatePolicyException.Artifact(entry);
                }
            }
        }

        if (!authority.Artifacts.Any(a => a.Id == test && a.Kind == "test") || archives.Count != 0 || released.Count != 0 || consumers.Count != entries.Count
            || !consumers.Where(entry => entry == test || !content.ContainsKey(entry)).ToHashSet(StringComparer.Ordinal).SetEquals(suite.EntryIdentities.Keys))
        {
            throw CandidatePolicyException.Artifact(archives.Keys.FirstOrDefault() ?? released.FirstOrDefault() ?? entries.Keys.FirstOrDefault(id => !consumers.Contains(id)) ?? test);
        }

        CheckImages(suite, bindings.GetProperty("run"), inputs, producer.GetProperty("images"));
    }

    private static void CheckImages(CandidateSuiteEnrollment suite, JsonElement run, JsonElement inputs, JsonElement receipt)
    {
        if (suite.Images.Count == 0 || S(receipt, "runId") != S(run, "runId") || S(receipt, "attemptId") != S(run, "attemptId")
            || S(receipt, "environmentId") != S(run, "environmentId") || S(receipt, "mappingHash") != S(inputs, "mappingSha256"))
        {
            throw new CandidatePolicyException("dependency-image-proof-required");
        }

        HashSet<string> missing = new(suite.Images.Keys, StringComparer.Ordinal);
        HashSet<string> containers = [with(StringComparer.Ordinal)];
        foreach (JsonElement image in receipt.GetProperty("images").EnumerateArray())
        {
            string id = S(image, "resourceId");
            if (!missing.Remove(id))
            {
                throw CandidatePolicyException.Artifact(id);
            }

            JsonElement pin = suite.Images[id];
            string reference = S(pin, "reference");
            string manifest = S(pin, "manifest");
            string config = S(pin, "config");
            if (!IsDigest(manifest) || !IsDigest(config) || !IsDigest(S(pin, "index"))
                || S(image, "catalogImage") != reference || S(image, "indexDigest") != S(pin, "index")
                || S(image, "expectedManifestDigest") != manifest || S(image, "expectedConfigDigest") != config
                || !containers.Add(S(image, "containerId")) || !IsDigest("sha256:" + S(image, "containerId"))
                || S(image, "expectedReference") != reference[..reference.LastIndexOf(':')] + "@" + manifest
                || (S(image, "observedReference") != S(image, "expectedReference") && S(image, "observedReference") != reference + "@" + manifest)
                || (S(image, "observedImageId") != config && S(image, "observedImageId") != manifest))
            {
                throw CandidatePolicyException.Artifact(id);
            }
        }

        if (missing.Count > 0)
        {
            throw CandidatePolicyException.Artifact(missing.First());
        }
    }

    private static bool IsArchive(string value) => value is { Length: 88 } && Convert.TryFromBase64String(value, new byte[64], out int count) && count == 64;

    private static bool IsDigest(string value) => value is { Length: 71 } && value.StartsWith("sha256:", StringComparison.Ordinal) && value[7..].All(char.IsAsciiHexDigitLower);

    private static string S(JsonElement row, string name) => row.GetProperty(name).GetString()!;
}