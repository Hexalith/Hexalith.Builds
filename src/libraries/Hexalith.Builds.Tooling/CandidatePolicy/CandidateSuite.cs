// <copyright file="CandidateSuite.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.CandidatePolicy;

using System.Security.Cryptography;
using System.Text.Encodings.Web;
using System.Text.Json;

using Hexalith.Builds.Tooling.Runtime;

/// <summary>Canonical suite inputs and observations for one measured MTP invocation.</summary>
internal static class CandidateSuite
{
    private static readonly JsonSerializerOptions _json = new() { Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping };

    /// <summary>Hashes compact UTF-8 JSON with ordinal keys, ordered arrays and integer numbers.</summary>
    /// <param name="value">Canonical record.</param>
    /// <returns>Bare lowercase SHA-256.</returns>
    internal static string Digest(object value)
    {
        using MemoryStream stream = new();
        using (Utf8JsonWriter writer = new(stream, new JsonWriterOptions { Encoder = _json.Encoder }))
        {
            Emit(JsonSerializer.SerializeToElement(value), writer);
        }

        return Convert.ToHexStringLower(SHA256.HashData(stream.ToArray()));
    }

    /// <summary>Checks enrollment before starting the candidate build.</summary>
    /// <param name="suite">Protected definition.</param>
    /// <param name="selected">Exact selected test.</param>
    /// <exception cref="CandidatePolicyException">Unapproved or incomplete suite.</exception>
    internal static void Require(CandidateSuiteEnrollment? suite, ModuleTestSelection selected)
    {
        if (suite is null || suite.EntryIdentities is null || suite.ReleasedArchives is null || suite.Images is null || suite.RequiredTestIds is not { Count: > 0 } ids || suite.Sources is not { Count: > 0 }
            || !ids.SequenceEqual(ids.Distinct(StringComparer.Ordinal).Order(StringComparer.Ordinal))
            || ids.Any(id => string.IsNullOrWhiteSpace(id) || id.Length > 200 || id.LastIndexOf('.') <= 0 || id.EndsWith('.')
                || !id.All(c => char.IsAsciiLetterOrDigit(c) || c is '.' or '_'))
            || selected.Executor != "mtp" || selected.Mode != "package" || selected.DaprRuntimeVersion is not null
            || !string.Equals(suite.ManifestSha256, selected.ManifestHash, StringComparison.OrdinalIgnoreCase) || !string.Equals(suite.ProjectSha256, selected.EntryHash, StringComparison.OrdinalIgnoreCase)
            || !JsonElement.DeepEquals(suite.Profile, JsonSerializer.SerializeToElement(new
            {
                name = selected.Name,
                executor = selected.Executor,
                entry = selected.Entry,
                reportFormat = "trx",
                executionTimeoutSeconds = selected.ExecutionTimeoutSeconds,
                stopTimeoutSeconds = selected.StopTimeoutSeconds,
                mode = selected.Mode,
            }))
            || suite.Configuration.ValueKind != JsonValueKind.Object || !suite.Configuration.TryGetProperty("selector", out JsonElement selector)
            || !selector.ValueEquals("all") || (selected.ModuleId == "memories" && !ids.SequenceEqual(MemoriesCandidate.RequiredIds)))
        {
            throw new CandidatePolicyException("candidate-suite-enrollment-required");
        }

        // This is the approved Memories inventory.v1.json configuration, including its selector,
        // protocol constants, client tokens, timing and fixture settings.
        if (selected.ModuleId == "memories")
        {
            const string directory = "tests/" + MemoriesCandidate.Test + "/";
            string[] sources =
            [
                "Directory.Build.props", "Directory.Build.targets", "Directory.Packages.props", "tests/Directory.Build.props",
                "tests/Directory.Packages.props", directory + "CandidateOperations.cs", directory + "CandidateSession.cs", directory + "IngestSearch.cs",
            ];
            if (Digest(suite.Configuration) != "70a75ce881a887e14c6c9db3ea8951fe7652846b444c8677352b3f4e95ce613f"
                || !sources.All(suite.Sources.ContainsKey) || selected is not { ExecutionTimeoutSeconds: 300, StopTimeoutSeconds: 90, Name: "platform-candidate" })
            {
                throw new CandidatePolicyException("candidate-suite-enrollment-mismatch");
            }
        }
    }

    /// <summary>Checks effective timing, required bootstrap and the selected endpoint before handoff and validation.</summary>
    /// <param name="suite">Protected settings.</param>
    /// <param name="bindings">Actual execution.</param>
    /// <exception cref="CandidatePolicyException">Unapproved runtime parameters.</exception>
    internal static void RequireEnvironment(CandidateSuiteEnrollment suite, JsonElement bindings)
    {
        JsonElement deadlines = bindings.GetProperty("deadlines");
        JsonElement execution = deadlines.GetProperty("execution");
        if (!execution.GetProperty("state").ValueEquals("populated")
            || execution.GetProperty("effectiveSeconds").GetInt32() != suite.Profile.GetProperty("executionTimeoutSeconds").GetInt32()
            || deadlines.GetProperty("startup").GetProperty("effectiveSeconds").GetInt32() != suite.Configuration.GetProperty("startupSeconds").GetInt32())
        {
            throw new CandidatePolicyException("candidate-deadline-required");
        }

        JsonElement environment = bindings.GetProperty("environment");
        if (suite.Profile.GetProperty("entry").ValueEquals(MemoriesCandidate.Entry))
        {
            if (!environment.GetProperty("startupTasks").GetProperty("tasks").EnumerateArray().Any(task =>
                task.GetProperty("taskId").ValueEquals("tenants/create-synthetic-tenant") && task.GetProperty("required").GetBoolean() && task.GetProperty("status").ValueEquals("passed")))
            {
                throw new CandidatePolicyException("candidate-startup-task-required");
            }

            JsonElement[] resources = [.. environment.GetProperty("resources").EnumerateArray().Where(row => row.GetProperty("resourceId").ValueEquals("memories"))];
            if (resources is not [var resource] || !resource.GetProperty("moduleId").ValueEquals("memories")
                || resource.GetProperty("endpoints").EnumerateArray().Where(e => e.GetProperty("name").ValueEquals("dapr-invocation")).ToArray() is not [var endpoint]
                || !endpoint.GetProperty("protocol").ValueEquals("http") || !Uri.TryCreate(endpoint.GetProperty("uri").GetString(), UriKind.Absolute, out Uri? uri)
                || !uri.IsLoopback || uri.Scheme != Uri.UriSchemeHttp || uri.Port <= 0 || uri.UserInfo.Length != 0 || uri.Query.Length != 0 || uri.Fragment.Length != 0
                || !suite.Configuration.GetProperty("invocationPrefix").ValueEquals(uri.AbsolutePath))
            {
                throw new CandidatePolicyException("candidate-endpoint-mismatch");
            }
        }
    }

    /// <summary>Measures the actual files and invocation, independently on each side of launch.</summary>
    /// <param name="plan">Original execution plan.</param>
    /// <param name="invocation">Observed argument vector when available.</param>
    /// <param name="cancellationToken">Existing launch or processing deadline.</param>
    /// <returns>Content hashes and invocation.</returns>
    /// <exception cref="CandidatePolicyException">An input or command changed.</exception>
    internal static JsonElement Measure(CompositionRunPlan plan, IReadOnlyList<string>? invocation, CancellationToken cancellationToken)
    {
        CandidateSuiteEnrollment suite = plan.CandidatePolicy!.Suite!;
        ModuleTestSelection selected = plan.SelectedTest!;
        Require(suite, selected);
        string root = plan.SourceMapping!.Root;
        string entry = NativeTestExecutor.CandidateTestEntry(plan.SourceMapping.Candidate!, selected.Entry, plan.CandidateExpected!.Value, cancellationToken);
        string[] argv = ["dotnet", entry, "--results-directory", Path.Combine(plan.Workspace, "native-tests"), "--report-xunit-trx", "--report-xunit-trx-filename", "native.trx"];
        if (invocation is not null && !argv.SequenceEqual(invocation))
        {
            throw new CandidatePolicyException("candidate-invocation-mismatch");
        }

        string directory = Path.GetDirectoryName(Path.Combine(root, selected.Entry))!;
        EnumerationOptions enumeration = new() { RecurseSubdirectories = true, AttributesToSkip = FileAttributes.ReparsePoint, IgnoreInaccessible = false };
        if (Directory.EnumerateFiles(directory, "*", enumeration)
            .Any(Unapproved))
        {
            throw new CandidatePolicyException("candidate-suite-source-mismatch");
        }

        Dictionary<string, string> sources = [with(StringComparer.Ordinal)];
        foreach ((string path, string expected) in suite.Sources)
        {
            if (!ModuleTestSelection.IsOwnedEntry(root, path) || Hash(Path.Combine(root, path), root) != expected)
            {
                throw new CandidatePolicyException("candidate-suite-source-mismatch");
            }

            sources.Add(path, expected);
        }

        string manifest = Hash(plan.PlatformDeclarationPaths[0], root);
        string project = Hash(Path.Combine(root, selected.Entry), root);
        string entrySha256 = Hash(entry, plan.Workspace);
        string runtimeConfigSha256 = Hash(Path.ChangeExtension(entry, "runtimeconfig.json"), plan.Workspace);
        string depsSha256 = Hash(Path.ChangeExtension(entry, "deps.json"), plan.Workspace);
        string test = Path.GetFileNameWithoutExtension(entry);
        if (suite.EntryIdentities.GetValueOrDefault(test) != "sha256:" + entrySha256 || suite.RuntimeConfigSha256 != runtimeConfigSha256 || suite.DepsSha256 != depsSha256)
        {
            throw CandidatePolicyException.Artifact(test);
        }

        cancellationToken.ThrowIfCancellationRequested();
        return manifest != suite.ManifestSha256 || project != suite.ProjectSha256
            ? throw new CandidatePolicyException("candidate-suite-source-mismatch")
            : JsonSerializer.SerializeToElement(new
            {
                argv = invocation ?? argv,
                entrySha256,
                runtimeConfigSha256,
                depsSha256,
                mappingSha256 = plan.SourceMapping.ContentHash.ToLowerInvariant(),
                manifestSha256 = manifest,
                projectSha256 = project,
                sources,
            });

        bool Unapproved(string file)
        {
            cancellationToken.ThrowIfCancellationRequested();
            return Path.GetExtension(file) is ".cs" or ".props" or ".targets" && !suite.Sources.ContainsKey(Path.GetRelativePath(root, file));
        }

        string Hash(string path, string owner) => Convert.ToHexStringLower(HashFile(path, owner, HashAlgorithmName.SHA256, cancellationToken));
    }

    /// <summary>Derives the declaration from measured input bytes and resolved nonsecret bindings.</summary>
    /// <param name="suite">Protected definition.</param>
    /// <param name="bindings">Selected environment.</param>
    /// <param name="inputs">Original measurements.</param>
    /// <returns>Version one declaration.</returns>
    internal static JsonElement Declare(CandidateSuiteEnrollment suite, JsonElement bindings, JsonElement inputs)
    {
        string[] ids = [.. suite.RequiredTestIds];
        string[][] mapping = [.. ids.Select(id => new[] { id[..id.LastIndexOf('.')], id[(id.LastIndexOf('.') + 1)..], id })];
        string requiredSetSha256 = Digest(ids);
        JsonElement profile = suite.Profile;
        JsonElement environment = bindings.GetProperty("environment");
        JsonElement endpoint = environment.GetProperty("resources").EnumerateArray()
            .Single(row => row.GetProperty("resourceId").GetString() == suite.Configuration.GetProperty("resource").GetString())
            .GetProperty("endpoints").EnumerateArray().Single(row => row.GetProperty("name").GetString() == suite.Configuration.GetProperty("endpoint").GetString());
        string definition = Digest(new
        {
            profile,
            manifestSha256 = inputs.GetProperty("manifestSha256"),
            projectSha256 = inputs.GetProperty("projectSha256"),
            sources = inputs.GetProperty("sources"),
            entrySha256 = inputs.GetProperty("entrySha256"),
            requiredSetSha256,
            mapping,
        });
        string configuration = Digest(new
        {
            configuration = suite.Configuration,
            profile,
            argv = inputs.GetProperty("argv"),
            runtimeConfigSha256 = inputs.GetProperty("runtimeConfigSha256"),
            depsSha256 = inputs.GetProperty("depsSha256"),
            mappingSha256 = inputs.GetProperty("mappingSha256"),
            composition = environment.GetProperty("composition"),
            catalog = environment.GetProperty("catalog"),
            isolation = environment.GetProperty("isolation"),
            run = bindings.GetProperty("run"),
            endpoint,
        });
        return JsonSerializer.SerializeToElement(new
        {
            state = "populated",
            suiteId = profile.GetProperty("name"),
            suiteContentIdentity = "sha256:" + definition,
            configurationContentIdentity = "sha256:" + configuration,
            requiredTestSetContentIdentity = "sha256:" + requiredSetSha256,
            requiredTestIds = ids,
        });
    }

    /// <summary>Reconciles individual inspected executions with the independently measured launch.</summary>
    /// <param name="execution">Observed invocation identities.</param>
    /// <param name="outcomes">Joined TRX results.</param>
    /// <returns>Version one completion.</returns>
    internal static JsonElement Completion(JsonElement execution, IReadOnlyDictionary<string, string> outcomes)
    {
        string[] ids = [.. outcomes.Keys.Order(StringComparer.Ordinal)];
        int passed = outcomes.Values.Count(x => x == "passed");
        int failed = outcomes.Values.Count(x => x == "failed");
        return JsonSerializer.SerializeToElement(new
        {
            state = "populated",
            executedSuiteContentIdentity = execution.GetProperty("suiteContentIdentity"),
            executedConfigurationContentIdentity = execution.GetProperty("configurationContentIdentity"),
            requiredTestSetContentIdentity = "sha256:" + Digest(ids),
            counts = new { required = execution.GetProperty("requiredTestIds").GetArrayLength(), executed = passed + failed, completed = passed + failed, passed, failed, skipped = ids.Length - passed - failed },
            tests = ids.Select(id => new { testId = id, outcome = outcomes[id] }),
        });
    }

    /// <summary>Hashes a held regular input within the current deadline.</summary>
    /// <param name="path">Measured input.</param>
    /// <param name="owner">Owned root.</param>
    /// <param name="algorithm">Digest algorithm.</param>
    /// <param name="cancellationToken">Existing deadline.</param>
    /// <returns>Raw hash.</returns>
    /// <exception cref="IOException">Unreadable or changing input.</exception>
    internal static byte[] HashFile(string path, string owner, HashAlgorithmName algorithm, CancellationToken cancellationToken)
    {
        cancellationToken.ThrowIfCancellationRequested();
        if (!SelectedNativeTestReport.IsOwnedRegularPath(path, owner))
        {
            throw new IOException("Unowned candidate input.");
        }

        using FileStream file = SelectedNativeTestReport.OpenWithoutBlocking(path);
        if (!file.CanSeek || file.Length <= 0)
        {
            throw new IOException("Unreadable candidate input.");
        }

        long remaining = file.Length;
        using IncrementalHash hash = IncrementalHash.CreateHash(algorithm);
        byte[] buffer = new byte[65536];
        while (remaining > 0)
        {
            cancellationToken.ThrowIfCancellationRequested();
            int size = (int)Math.Min(remaining, buffer.Length);
            file.ReadExactly(buffer.AsSpan(0, size));
            hash.AppendData(buffer, 0, size);
            remaining -= size;
        }

        return file.ReadByte() == -1 ? hash.GetHashAndReset() : throw new IOException("Changed candidate input.");
    }

    private static void Emit(JsonElement element, Utf8JsonWriter writer)
    {
        switch (element.ValueKind)
        {
            case JsonValueKind.Array:
                writer.WriteStartArray();
                foreach (JsonElement value in element.EnumerateArray())
                {
                    Emit(value, writer);
                }

                writer.WriteEndArray();
                break;
            case JsonValueKind.Object:
                writer.WriteStartObject();
                foreach (JsonProperty property in element.EnumerateObject().OrderBy(p => p.Name, StringComparer.Ordinal))
                {
                    writer.WritePropertyName(property.Name);
                    Emit(property.Value, writer);
                }

                writer.WriteEndObject();
                break;
            case JsonValueKind.Number:
                writer.WriteNumberValue(element.GetInt64());
                break;
            case JsonValueKind.Null:
            case JsonValueKind.String:
            case JsonValueKind.True:
            case JsonValueKind.False:
                element.WriteTo(writer);
                break;
            case JsonValueKind.Undefined:
                throw new JsonException();
            default:
                throw new InvalidOperationException();
        }
    }
}