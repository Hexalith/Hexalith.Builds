// <copyright file="CandidateRunnerTests.Observations.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.ModuleTool.Tests;

using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;

using Hexalith.Builds.Tooling.CandidatePolicy;
using Hexalith.Builds.Tooling.Diagnostics;
using Hexalith.Builds.Tooling.Runtime;
using Hexalith.Builds.Tooling.TestEnvironment;

using Shouldly;

using Xunit;

public sealed partial class CandidateRunnerTests
{
    /// <summary>Verifies cross-language bytes and every entry of the independent matrix.</summary>
    [Fact]
    public void DigestsMatchIndependentPlatformVector()
    {
        JsonNode vector = Vector();
        JsonNode config = vector["configuration"]!;
        JsonElement bindings = JsonSerializer.SerializeToElement(new
        {
            run = config["run"],
            environment = new
            {
                composition = config["composition"],
                catalog = config["catalog"],
                isolation = config["isolation"],
                resources = new[] { new { resourceId = "memories", endpoints = new[] { config["endpoint"] } } },
            },
        });
        JsonElement declaration = CandidateSuite.Declare(vector["Suite"]!.Deserialize<CandidateSuiteEnrollment>()!, bindings, vector["inputs"]!.Deserialize<JsonElement>());
        foreach ((string field, string key) in new[] { ("suite", "suiteContentIdentity"), ("configuration", "configurationContentIdentity"), ("required", "requiredTestSetContentIdentity") })
        {
            declaration.GetProperty(key).GetString().ShouldBe("sha256:" + vector["digests"]![field]!.GetValue<string>());
        }
    }

    /// <summary>An interrupted execution retains only its issued declaration and previously witnessed loads.</summary>
    /// <param name="cause">First terminal cause.</param>
    /// <returns>Two validated snapshots spanning cleanup.</returns>
    [Theory]
    [InlineData("execution-timeout")]
    [InlineData("run-cancelled")]
    public async Task InterruptedCaptureRetainsOriginalWithoutCompletionAsync(string cause)
    {
        using PlatformManifestTestWorkspace workspace = new();
        using CandidateGateFixture fixture = new("Hexalith/Hexalith.Memories", "memories");
        CancellationToken token = TestContext.Current.CancellationToken;
        CandidatePolicyBinding binding = await fixture.Gate.ResolveAsync(fixture.Sign(), token).ConfigureAwait(true);
        (JsonObject descriptor, JsonObject result) = Evidence(binding, fixture.Context);
        CandidateGateConfiguration config = Observe(fixture.Configuration, descriptor, result, new ToolQualificationFixture(), "original");
        JsonElement snapshot = descriptor["bindings"]!.Deserialize<JsonElement>();
        (ModuleTestSelection selected, CompositionRunState original) = LocalRunLifecycleFixture.Create(workspace, "package");
        CompositionRunState state = original with
        {
            RunId = binding.RunId,
            AttemptId = binding.AttemptId,
            EnvironmentId = "sample-environment",
            CandidatePolicy = binding,
            ExecutionContext = fixture.Context,
            CreatedAt = snapshot.GetProperty("deadlines").GetProperty("startup").GetProperty("originAt").GetDateTimeOffset(),
            StartupDeadlineUtc = snapshot.GetProperty("deadlines").GetProperty("startup").GetProperty("expiresAt").GetDateTimeOffset(),
        };
        bool cancelled = cause == "run-cancelled";
        ToolOutcome outcome = new(cancelled ? ToolExitCode.Cancelled : ToolExitCode.ProductOrTest, ToolPhase.Test, ToolFailureCategory.ProductOrTest, "HXT007");
        ModuleTestRunRecord record = new(binding.RunId, binding.RunId, selected, null, null, null, null, null, false, [], cancelled ? "cancelled" : "failed", outcome, DateTimeOffset.UtcNow, "unknown", new([], [], true))
        {
            TerminalCause = cause,
            EnvironmentBindings = snapshot,
        };
        string directory = Path.Combine(workspace.Root, "diagnostics");
        CandidateArtifactMap map = new(workspace.Root, "Hexalith.Memories", config.Artifacts!) { CaptureKey = RandomNumberGenerator.GetBytes(32) };
        string path = await TestResultWriter.WriteFirstAsync(directory, state, record, map, token).ConfigureAwait(true);
        ModuleTestRunRecord cleanup = record with { CleanupDisposition = "complete", CleanupAttemptId = CompositionRunPlanFactory.NewRunId(), RemainingResources = new([], []) };
        _ = await TestResultWriter.WriteAsync(directory, state, cleanup, token).ConfigureAwait(true);
        JsonElement retained = TestEnvironmentContractReader.ReadResult(path, token).Document!.Value;
        retained.GetProperty("terminal").GetProperty("cause").GetString().ShouldBe(cause);
        JsonElement bindings = retained.GetProperty("bindings");
        JsonElement.DeepEquals(snapshot.GetProperty("suite"), bindings.GetProperty("suite")).ShouldBeTrue();
        bindings.GetProperty("suite").GetProperty("completion").GetProperty("state").GetString().ShouldBe("not-yet-populated");
        bindings.GetProperty("artifacts").GetProperty("loaded").GetProperty("items").GetArrayLength().ShouldBe(1);
        File.Exists(Path.Combine(directory, "candidate-capture.json")).ShouldBeFalse();
    }

    private static JsonNode Vector() => JsonNode.Parse(File.ReadAllBytes(Path.Combine(PlatformManifestTestWorkspace.RepositoryRoot, "test/fixtures/module/candidate-observations-v1.json")))!;

    private static CandidateGateConfiguration Observe(CandidateGateConfiguration config, JsonObject descriptor, JsonObject result, ToolQualificationFixture records, string mutation)
    {
        JsonNode vector = Vector();
        if (mutation == "stale-config")
        {
            vector["Suite"]!["Configuration"]!["pollSeconds"] = 20;
        }

        if (mutation == "missing-source")
        {
            vector["Suite"]!["Sources"] = new JsonObject { ["tests/Other.cs"] = new string('1', 64) };
            vector["inputs"]!["sources"] = vector["Suite"]!["Sources"]!.DeepClone();
        }

        CandidateArtifact[] inventory = vector["Artifacts"]!.Deserialize<CandidateArtifact[]>()!;
        CandidateSuiteEnrollment suite = vector["Suite"]!.Deserialize<CandidateSuiteEnrollment>()!;
        JsonElement inputs = vector["inputs"]!.Deserialize<JsonElement>();
        Dictionary<string, string> members = vector["content"]!.Deserialize<Dictionary<string, string>>()!;
        JsonNode before = descriptor["bindings"]!;
        JsonNode environment = before["environment"]!;
        environment["resources"]![0]!["resourceId"] = "memories";
        environment["resources"]![0]!["moduleId"] = "memories";
        environment["resources"]![0]!["endpoints"]![0] = vector["configuration"]!["endpoint"]!.DeepClone();
        environment["readiness"]!["resources"]![0]!["resourceId"] = "memories";
        environment["startupTasks"]!["tasks"] = JsonSerializer.SerializeToNode(new[] { new { taskId = "tenants/create-synthetic-tenant", required = true, status = "passed", diagnosticIds = Array.Empty<string>() } });
        if (mutation == "no-task")
        {
            environment["startupTasks"]!["tasks"] = new JsonArray();
        }

        if (mutation != "no-timeout")
        {
            before["deadlines"]!["execution"] = JsonSerializer.SerializeToNode(new { state = "populated", origin = "test-execution-started", originAt = "2026-10-22T12:00:10Z", effectiveSeconds = 300, expiresAt = "2026-10-22T12:05:10Z", configurationContentIdentity = "sha256:" + new string('1', 64) });
        }

        JsonArray expected = [];
        JsonArray loaded = [];
        Dictionary<string, string> entries = new(suite.EntryIdentities, StringComparer.Ordinal);
        Dictionary<string, string> archives = new(suite.ReleasedArchives, StringComparer.Ordinal);
        foreach (CandidateArtifact item in inventory)
        {
            string id = item.Id;
            string module = item.Catalog?.ModuleId ?? "memories";
            expected.Add(JsonSerializer.SerializeToNode(new
            {
                artifactId = id,
                moduleId = module,
                kind = item.Kind,
                version = item.Version,
                repository = item.Catalog?.Repository ?? config.Repository,
                committedRevision = item.Catalog?.CommittedRevision ?? CandidateGateFixture.Merge,
                configuration = "Release",
                contentIdentity = members[id],
            }));
            if (item.Project is not null && item.Kind is "contracts" or "server" or "extension")
            {
                archives.Add(id, Convert.ToBase64String(SHA512.HashData(System.Text.Encoding.UTF8.GetBytes(id))));
            }

            foreach ((string entry, string role) in item.Consumers)
            {
                entries[entry] = members.GetValueOrDefault(entry) ?? suite.EntryIdentities[entry];
                loaded.Add(JsonSerializer.SerializeToNode(new { artifactId = id, moduleId = module, consumerId = entry, consumerKind = role, contentIdentity = members[id] }));
            }
        }

        expected.Count.ShouldBe(25);
        loaded.Count.ShouldBe(75);
        before["artifacts"]!["expected"] = new JsonObject { ["state"] = "populated", ["items"] = expected };
        before["artifacts"]!["loaded"] = new JsonObject { ["state"] = "populated", ["items"] = new JsonArray(loaded[0]!.DeepClone()) };
        JsonElement declaration = CandidateSuite.Declare(suite, before.Deserialize<JsonElement>(), inputs);
        before["suite"]!["declared"] = JsonNode.Parse(declaration.GetRawText());
        before["suite"]!["completion"] = new JsonObject { ["state"] = "not-yet-populated" };
        JsonNode after = before.DeepClone();
        result["bindings"] = after;
        if (mutation != "no-timeout")
        {
            after["deadlines"]!["execution"]!["actualDurationSeconds"] = 1;
        }

        after["artifacts"]!["loaded"]!["items"] = loaded;
        JsonElement completion = CandidateSuite.Completion(declaration, suite.RequiredTestIds.ToDictionary(t => t, _ => "passed", StringComparer.Ordinal));
        after["suite"]!["completion"] = JsonNode.Parse(completion.GetRawText());
        string reportIdentity = "sha256:" + new string('8', 64);
        result["diagnostics"] = JsonSerializer.SerializeToNode(new[] { new { id = "native-report", classification = "internal", redacted = true, reference = "native.trx", contentIdentity = reportIdentity } });
        JsonElement imageReceipt = Images(suite, before["run"]!, inputs);
        JsonElement terminal = after.Deserialize<JsonElement>();
        JsonElement producer = CandidateObservation.Producer(terminal, archives, entries, imageReceipt);
        JsonElement observations = JsonSerializer.SerializeToElement(new { original = before, executed = inputs, producer, reportIdentity });
        byte[] key = RandomNumberGenerator.GetBytes(32);
        if (mutation == "replay")
        {
            JsonNode prior = after.DeepClone();
            prior["run"]!["attemptId"] = "earlier-attempt";
            terminal = prior.Deserialize<JsonElement>();
        }

        byte[] envelope = CandidateObservation.Seal(key, observations, terminal, result["terminal"]!.Deserialize<JsonElement>());
        if (mutation != "capture")
        {
            records.Capture = () => (mutation == "wrong-key" ? RandomNumberGenerator.GetBytes(32) : key, envelope);
        }

        Mutate(mutation, before, after, result, loaded, members, vector);
        return config with
        {
            Suite = mutation == "absent-suite" ? null : Frozen(vector["Suite"]!, mutation),
            Artifacts = mutation == "inventory" ? null : inventory,
            ArtifactContentIdentities = mutation == "producer" ? null : members,
            ArtifactEvidenceIdentity = mutation == "aggregate" ? null : producer.GetProperty("artifactEvidenceIdentity").GetString(),
        };
    }

    private static CandidateSuiteEnrollment Frozen(JsonNode frozen, string mutation)
    {
        if (mutation is "dispatch" or "host-source" || mutation.StartsWith("review-", StringComparison.Ordinal))
        {
            foreach (string entry in frozen["EntryIdentities"]!.AsObject().Select(pair => pair.Key).ToArray())
            {
                frozen["EntryIdentities"]![entry] = entry.StartsWith("Hexalith.Builds.", StringComparison.Ordinal) && mutation != "host-source"
                    ? "platformAcceptance"
                    : "reviewed";
            }

            frozen["RuntimeConfigSha256"] = "reviewed";
            frozen["DepsSha256"] = "reviewed";
        }

        return frozen.Deserialize<CandidateSuiteEnrollment>()!;
    }

    private static JsonElement Images(CandidateSuiteEnrollment suite, JsonNode run, JsonElement inputs)
    {
        return JsonSerializer.SerializeToElement(new
        {
            runId = run["runId"],
            attemptId = run["attemptId"],
            environmentId = run["environmentId"],
            mappingHash = inputs.GetProperty("mappingSha256"),
            images = suite.Images.Select(pair =>
            {
                JsonElement pin = pair.Value;
                string image = pin.GetProperty("reference").GetString()!;
                string reference = image[..image.LastIndexOf(':')] + "@" + pin.GetProperty("manifest").GetString();
                return new
                {
                    resourceId = pair.Key,
                    catalogImage = image,
                    indexDigest = pin.GetProperty("index"),
                    expectedReference = reference,
                    expectedManifestDigest = pin.GetProperty("manifest"),
                    expectedConfigDigest = pin.GetProperty("config"),
                    observedReference = reference,
                    observedImageId = pin.GetProperty("config"),
                    containerId = CandidateSuite.Digest(pair.Key),
                };
            }),
        });
    }

    private static void Mutate(string mutation, JsonNode before, JsonNode after, JsonNode result, JsonArray loads, Dictionary<string, string> members, JsonNode vector)
    {
        JsonArray tests = after["suite"]!["completion"]!["tests"]!.AsArray();
        JsonNode suite = vector["Suite"]!;
        string changed = "sha256:" + new string('0', 64);
        switch (mutation)
        {
            case "report-change":
                result["diagnostics"]![0]!["contentIdentity"] = changed;
                break;
            case "both-suite":
                before["suite"]!["declared"]!["configurationContentIdentity"] = changed;
                after["suite"]!["declared"]!["configurationContentIdentity"] = changed;
                after["suite"]!["completion"]!["executedConfigurationContentIdentity"] = changed;
                break;
            case "both-dll":
                before["artifacts"]!["expected"]!["items"]![0]!["contentIdentity"] = changed;
                after["artifacts"]!["expected"]!["items"]![0]!["contentIdentity"] = changed;
                before["artifacts"]!["loaded"]!["items"]![0]!["contentIdentity"] = changed;
                foreach (JsonNode? item in loads.Where(row => row!["artifactId"]!.GetValue<string>() == MemoriesCandidate.Contracts))
                {
                    item!["contentIdentity"] = changed;
                }

                break;
            case "member":
                members[MemoriesCandidate.Contracts] = changed;
                break;
            case "extra-member":
                members["foreign"] = changed;
                break;
            case "duplicate-id":
                tests.Add(tests[0]!.DeepClone());
                break;
            case "malformed-id":
                _ = tests[0]!.AsObject().Remove("testId");
                break;
            case "missing-id":
                tests.RemoveAt(0);
                break;
            case "replaced-id":
                tests[0]!["testId"] = "Other.Fact";
                break;
            case "extra-id":
                tests.Add(new JsonObject { ["testId"] = "Other.Fact", ["outcome"] = "passed" });
                break;
            case "empty-id":
                before["suite"]!["declared"]!["requiredTestIds"] = new JsonArray();
                after["suite"]!["declared"]!["requiredTestIds"] = new JsonArray();
                break;
            case "failed-id":
            case "skipped-id":
                tests[0]!["outcome"] = mutation.Split('-')[0];
                break;
            case "no-loads":
                loads.Clear();
                break;
            case "no-artifacts":
                before["artifacts"]!["expected"]!["items"] = new JsonArray();
                after["artifacts"]!["expected"]!["items"] = new JsonArray();
                break;
            case "hide-gateway":
                loads.RemoveAt(4);
                break;
            case "no-reader":
                loads.RemoveAt(5);
                break;
            case "no-client":
                loads.RemoveAt(6);
                break;
            case "no-tests":
                loads.RemoveAt(7);
                break;
            case "no-services":
            case "prior-load":
                loads.RemoveAt(0);
                break;
            case "duplicate-entry":
                loads.Add(loads[0]!.DeepClone());
                break;
            case "role":
                loads[0]!["consumerKind"] = "mcpcli";
                break;
            case "frozen-client":
                loads[6]!["consumerId"] = "Hexalith.Memories.Cli";
                break;
            case "archive-pin":
                suite["ReleasedArchives"]!["Hexalith.EventStore.Contracts"] = Convert.ToBase64String(new byte[64]);
                break;
            case "image-pin":
                suite["Images"]!["tenants"]!["index"] = changed;
                break;
            case "entry-pin":
                suite["EntryIdentities"]!["Hexalith.McpCli"] = changed;
                break;
            case "wrong-pin":
                before["artifacts"]!["expected"]!["items"]![11]!["committedRevision"] = CandidateGateFixture.Head;
                after["artifacts"]!["expected"]!["items"]![11]!["committedRevision"] = CandidateGateFixture.Head;
                break;
            case "substitute-test":
                suite["EntryIdentities"]![MemoriesCandidate.Test] = changed;
                break;
            case "wrong-selector":
                suite["Configuration"]!["selector"] = "filter";
                break;
            case "changed-config":
                suite["Configuration"]!["pollSeconds"] = 20;
                break;
            case "baseline":
                before["candidate"] = new JsonObject { ["state"] = "populated", ["classification"] = "baseline-only", ["reason"] = "diagnostic" };
                after["candidate"] = before["candidate"]!.DeepClone();
                break;
            default:
                tests.Count.ShouldBe(2);
                break;
        }
    }
}