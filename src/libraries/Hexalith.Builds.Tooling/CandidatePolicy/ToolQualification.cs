// <copyright file="ToolQualification.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.CandidatePolicy;

using System.IO.Compression;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;

using Hexalith.Builds.Tooling.TestEnvironment;

/// <summary>Resolves external, purpose-specific records against fresh GitHub provenance.</summary>
internal static class ToolQualification
{
    private const string _platform = "Hexalith/Hexalith.Platform";
    private const string _builds = "Hexalith/Hexalith.Builds";
    private const string _current = "repos/" + _platform + "/contents/eng/tool-qualification/active.v1.json?ref=main";
    private static readonly Regex _workflow = new(@"\A\.github/workflows/[a-zA-Z0-9_-]+\.yml\z", RegexOptions.NonBacktracking);
    private static readonly string[] _kinds = ["buildsAdoption", "integrationQualification", "platformAcceptance"];

    /// <summary>Returns only authenticated references. Unavailable proof never blocks diagnostics or attaches.</summary>
    /// <param name="gate">Authenticated workflow client.</param>
    /// <param name="version">Original CLI version.</param>
    /// <param name="identity">Original binary manifest digest.</param>
    /// <param name="catalog">Resolved Builds commit.</param>
    /// <param name="platform">Composition commit when launching.</param>
    /// <param name="authority">Authenticated selection and runner-owned enrollment.</param>
    /// <param name="token">Operation cancellation.</param>
    /// <returns>Applicable records or no qualification credit.</returns>
    internal static async Task<(ToolReferences? References, CandidateSuiteEnrollment? Suite)> ResolveAsync(CandidateGateClient gate, string version, string identity, string? catalog, string? platform, CandidatePolicyBinding authority, CancellationToken token)
    {
        try
        {
            JsonElement policy = CandidateGateClient.Parse(gate.ReadQualification("policy.json"));
            JsonElement scope = policy.GetProperty("scope");
            JsonElement release = scope.GetProperty("release");
            Require(S(policy, "schema") == "hexalith.tool-trust.v1"
                && S(release, "version") == version && S(release, "contentIdentity") == identity
                && S(release, "buildsCommit") == catalog && catalog == gate.WorkflowCommit
                && gate.WorkflowTag == "v" + version && (platform is null || platform == S(scope, "platformCommit"))
                && Commit(S(scope, "platformCommit")) && Commit(S(scope, "referenceCommit"))
                && Digest(S(scope, "ownerLock")) && Convert.FromBase64String(S(release, "packageHash")).Length == 64);

            JsonElement candidate = authority.Candidate;
            string repository = S(candidate, "repository");
            string revision = S(candidate, "committedRevision");
            JsonElement link = await gate.ObservationAsync($"repos/{repository}/contents/references/Hexalith.Platform?ref={revision}", token).ConfigureAwait(false);
            Require(S(link, "type") == "submodule" && S(link, "submodule_git_url") == "https://github.com/Hexalith/Hexalith.Platform.git"
                && S(link, "sha") == S(scope, "platformCommit"));

            JsonElement issuers = policy.GetProperty("issuers");
            JsonElement active = await CurrentAsync(gate, token).ConfigureAwait(false);
            Require(issuers.EnumerateObject().Count() == 3 && active.EnumerateObject().Count() == 3);
            Dictionary<string, string> refs = [with(StringComparer.Ordinal)];
            HashSet<string> keys = [with(StringComparer.Ordinal)];
            HashSet<string> workflows = [with(StringComparer.Ordinal)];
            HashSet<long> runs = [];
            HashSet<long> artifacts = [];
            JsonElement acceptance = default;
            foreach (string kind in _kinds)
            {
                JsonElement pin = issuers.GetProperty(kind);
                JsonElement origin = pin.GetProperty("origin");
                JsonElement publication = active.GetProperty(kind);
                Require(JsonElement.DeepEquals(pin.GetProperty("publication"), publication)
                    && S(publication, "status") == "active" && runs.Add(Id(origin, "runId"))
                    && artifacts.Add(Id(publication, "artifactId"))
                    && workflows.Add(S(origin, "repository") + "/" + S(origin, "workflow")));
                await VerifyOriginAsync(gate, origin, kind, publication, token).ConfigureAwait(false);
                string reference = VerifyRecord(gate.ReadQualification(kind + ".zip"), kind, pin, kind == "buildsAdoption" ? release : scope, refs, keys, out JsonElement evidence);
                if (kind == "platformAcceptance")
                {
                    acceptance = evidence;
                }

                refs.Add(kind, reference);
            }

            // Do not mix two publication generations or cache launch-time approval.
            Require(JsonElement.DeepEquals(active, await CurrentAsync(gate, token).ConfigureAwait(false)));
            ToolReferences references = new(refs["buildsAdoption"], refs["integrationQualification"], refs["platformAcceptance"]);
            CandidateSuiteEnrollment? suite = authority.Suite;
            if (repository == "Hexalith/Hexalith.Memories" && suite is not null)
            {
                JsonElement reviewed = policy.GetProperty("candidate");
                Require(S(candidate, "moduleId") == "memories" && S(reviewed, "repository") == repository
                    && S(reviewed, "committedRevision") == revision && Commit(revision)
                    && S(reviewed, "platformAcceptance") == references.Acceptance);
                suite = ResolveSuite(suite, acceptance.GetProperty("releaseEntries"), reviewed);
            }

            return (references, suite);
        }
        catch (Exception error) when (error is JsonException or IOException or InvalidDataException or UnauthorizedAccessException
            or CryptographicException or FormatException or InvalidOperationException or ArgumentException or KeyNotFoundException
            or HttpRequestException or CandidatePolicyException { ArtifactId: null } or NotSupportedException
            || (error is OperationCanceledException && !token.IsCancellationRequested))
        {
            return (null, null);
        }
    }

    /// <summary>Resolves the frozen enrollment from the signed release and independent review only.</summary>
    /// <param name="suite">Protected enrollment with exact pins or explicit sources.</param>
    /// <param name="hosts">Signed entries from the accepted package.</param>
    /// <param name="reviewed">Independently provisioned measurements for this source.</param>
    /// <returns>Concrete hashes for launch and verification.</returns>
    /// <exception cref="CandidatePolicyException">An enrollment pin contradicts its authority.</exception>
    private static CandidateSuiteEnrollment ResolveSuite(CandidateSuiteEnrollment suite, JsonElement hosts, JsonElement reviewed)
    {
        JsonElement entries = reviewed.GetProperty("entries");
        Require(hosts.EnumerateObject().Count() == 2 && entries.EnumerateObject().Count() == 3
            && suite.EntryIdentities is { Count: 5 });
        Dictionary<string, string> pins = [with(StringComparer.Ordinal)];
        Add("Hexalith.Builds.Module.AppHost", hosts, "platformAcceptance");
        Add("Hexalith.Builds.Module.EventStoreHost", hosts, "platformAcceptance");
        Add("Hexalith.Platform.CatalogBuilder", entries, "reviewed");
        Add("Hexalith.McpCli", entries, "reviewed");
        Add(MemoriesCandidate.Test, entries, "reviewed");
        return suite with
        {
            EntryIdentities = pins,
            RuntimeConfigSha256 = Manifest("runtimeConfigSha256", suite.RuntimeConfigSha256),
            DepsSha256 = Manifest("depsSha256", suite.DepsSha256),
        };

        void Add(string id, JsonElement source, string marker)
        {
            string value = S(source, id);
            Require(Digest(value));
            string? expected = suite.EntryIdentities.GetValueOrDefault(id);
            if (expected != marker && expected != value)
            {
                throw CandidatePolicyException.Artifact(id);
            }

            pins.Add(id, value);
        }

        string Manifest(string field, string expected)
        {
            string value = S(reviewed, field);
            Require(Digest("sha256:" + value));
            return expected == "reviewed" || expected == value ? value : throw CandidatePolicyException.Artifact(MemoriesCandidate.Test);
        }
    }

    private static async Task<JsonElement> CurrentAsync(CandidateGateClient gate, CancellationToken token)
    {
        JsonElement index = CandidateGateClient.Parse(Contents(await gate.ObservationAsync(_current, token).ConfigureAwait(false)));
        Require(S(index, "schema") == "hexalith.tool-publications.v1");
        return index.GetProperty("records");
    }

    private static async Task VerifyOriginAsync(CandidateGateClient gate, JsonElement origin, string kind, JsonElement publication, CancellationToken token)
    {
        string repository = S(origin, "repository");
        string source = S(origin, "source");
        string workflow = S(origin, "workflow");
        long run = Id(origin, "runId");
        long attempt = Id(origin, "attempt");
        long repositoryId = Id(origin, "repositoryId");
        Require(repository == (kind == "buildsAdoption" ? _builds : _platform)
            && Commit(source) && _workflow.IsMatch(workflow));
        string prefix = "repos/" + repository + "/";
        byte[] workflowBytes = Contents(await gate.ObservationAsync(prefix + "contents/" + workflow + "?ref=" + source, token).ConfigureAwait(false));
        Require(Hash(workflowBytes) == S(origin, "workflowDigest"));

        long artifactId = Id(publication, "artifactId");
        JsonElement artifact = await gate.ObservationAsync(string.Create(System.Globalization.CultureInfo.InvariantCulture, $"{prefix}actions/artifacts/{artifactId}"), token).ConfigureAwait(false);
        JsonElement owner = artifact.GetProperty("workflow_run");
        Require(Id(artifact, "id") == artifactId && !artifact.GetProperty("expired").GetBoolean()
            && S(artifact, "name") == string.Create(System.Globalization.CultureInfo.InvariantCulture, $"{kind}-{run}-{attempt}") && S(artifact, "digest") == S(publication, "digest")
            && Id(owner, "id") == run && S(owner, "head_sha") == source
            && Id(owner, "repository_id") == repositoryId && Id(owner, "head_repository_id") == repositoryId);

        string path = string.Create(System.Globalization.CultureInfo.InvariantCulture, $"{prefix}actions/runs/{run}");
        foreach (string url in new[] { string.Create(System.Globalization.CultureInfo.InvariantCulture, $"{path}/attempts/{attempt}"), path })
        {
            JsonElement observed = await gate.ObservationAsync(url, token).ConfigureAwait(false);
            Require(Id(observed, "id") == run && Id(observed, "run_attempt") == attempt
                && S(observed, "status") == "completed" && S(observed, "conclusion") == "success"
                && S(observed, "path") == workflow && Id(observed, "workflow_id") == Id(origin, "workflowId")
                && S(observed, "head_sha") == source && S(observed, "head_branch") == "main"
                && S(observed, "event") is "push" or "workflow_dispatch"
                && Matches(observed.GetProperty("repository")) && Matches(observed.GetProperty("head_repository")));
        }

        bool Matches(JsonElement repo) => Id(repo, "id") == repositoryId && S(repo, "full_name") == repository;
    }

    private static string VerifyRecord(byte[] archive, string kind, JsonElement pin, JsonElement scope, Dictionary<string, string> prerequisites, HashSet<string> keys, out JsonElement evidence)
    {
        JsonElement publication = pin.GetProperty("publication");
        Require(Hash(archive) == S(publication, "digest"));
        using MemoryStream stream = new(archive, writable: false);
        using ZipArchive zip = new(stream, ZipArchiveMode.Read);
        Require(zip.Entries.Count == 2);
        byte[] raw = ReadEntry(zip, "record.json");
        string reference = Hash(raw);
        Require(reference == S(publication, "recordDigest"));
        using RSA rsa = RSA.Create();
        byte[] key = Convert.FromBase64String(S(pin, "key"));
        rsa.ImportSubjectPublicKeyInfo(key, out int read);
        Require(read == key.Length && rsa.KeySize >= 2048 && keys.Add(Hash(rsa.ExportSubjectPublicKeyInfo()))
            && rsa.VerifyData(raw, ReadEntry(zip, "record.sig"), HashAlgorithmName.SHA256, RSASignaturePadding.Pkcs1));

        JsonElement record = CandidateGateClient.Parse(raw);
        evidence = record.GetProperty("evidence");
        Require(record.EnumerateObject().Count() == 7 && S(record, "schema") == "hexalith.tool-qualification.v1"
            && S(record, "kind") == kind && S(record, "policyId") == TestEnvironmentContractReader.PolicyId
            && JsonElement.DeepEquals(record.GetProperty("origin"), pin.GetProperty("origin"))
            && JsonElement.DeepEquals(record.GetProperty("scope"), scope)
            && JsonElement.DeepEquals(record.GetProperty("prerequisites"), JsonSerializer.SerializeToElement(prerequisites))
            && Hash(Encoding.UTF8.GetBytes(evidence.GetRawText())) == S(pin, "evidenceDigest")
            && S(evidence, "purpose") == kind && S(evidence, "policyId") == TestEnvironmentContractReader.PolicyId
            && JsonElement.DeepEquals(evidence.GetProperty("scope"), scope));
        return reference;
    }

    private static byte[] ReadEntry(ZipArchive zip, string name)
    {
        ZipArchiveEntry entry = zip.Entries.Single(e => e.FullName == name);
        Require(entry.Length is > 0 and <= 262144);
        using Stream input = entry.Open();
        byte[] data = new byte[entry.Length];
        input.ReadExactly(data);
        Require(input.ReadByte() == -1);
        return data;
    }

    private static byte[] Contents(JsonElement response)
    {
        Require(S(response, "type") == "file" && S(response, "encoding") == "base64");
        return Convert.FromBase64String(S(response, "content"));
    }

    private static bool Commit(string value) => value.Length == 40 && value.All(char.IsAsciiHexDigitLower);

    private static bool Digest(string value) => value.Length == 71 && value.StartsWith("sha256:", StringComparison.Ordinal) && value.Skip(7).All(char.IsAsciiHexDigitLower);

    private static string Hash(byte[] bytes) => "sha256:" + Convert.ToHexStringLower(SHA256.HashData(bytes));

    private static string S(JsonElement value, string name) => value.GetProperty(name).GetString() ?? throw new InvalidDataException();

    private static long Id(JsonElement value, string name) => value.GetProperty(name).GetInt64() is > 0 and var id ? id : throw new InvalidDataException();

    private static void Require(bool valid)
    {
        if (!valid)
        {
            throw new InvalidDataException();
        }
    }
}
