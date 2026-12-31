// <copyright file="CandidatePolicyValidator.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.CandidatePolicy;

using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

using Hexalith.Builds.Tooling.Manifest;
using Hexalith.Builds.Tooling.Runtime;
using Hexalith.Builds.Tooling.TestEnvironment;

/// <summary>Applies the published selection and acceptance policy without treating JSON claims as authority.</summary>
public static class CandidatePolicyValidator
{
    private static readonly string[] _immutableFields = ["run", "candidate", "decision", "reuseLineage", "tool"];
    private static readonly string[] _environmentFields = ["composition", "mode", "executionContext", "catalog", "isolation", "resources"];
    private static readonly string[] _qualifications = ["buildsAdoption", "platformAcceptance", "integrationQualification"];
    private static readonly string[] _consumers = ["composed-host", "mcpcli", "tests"];
    private static readonly string[] _countFields = ["required", "executed", "completed", "passed"];

    /// <summary>Checks the selected suite and actual execution before provisioning.</summary>
    /// <param name="binding">The authenticated candidate.</param>
    /// <param name="moduleId">The selected declaration owner.</param>
    /// <param name="mode">The selected artifact mode.</param>
    /// <param name="context">The actual execution context.</param>
    /// <exception cref="CandidatePolicyException">A named policy prerequisite is not satisfied.</exception>
    /// <exception cref="ArgumentNullException">A required collaborator is absent.</exception>
    public static void ValidateSelection(CandidatePolicyBinding binding, string moduleId, string mode, JsonElement context)
    {
        ArgumentNullException.ThrowIfNull(binding);
        if (binding.Candidate.GetProperty("moduleId").GetString() != moduleId)
        {
            throw new CandidatePolicyException("candidate-module-mismatch");
        }

        if (mode != "package")
        {
            throw new CandidatePolicyException("package-release-ci-required");
        }

        RequireCi(context);
    }

    /// <summary>Rechecks authority and descriptor/result agreement before accepting candidate evidence.</summary>
    /// <param name="gate">The independently configured gate transport.</param>
    /// <param name="requestPath">The signed original request.</param>
    /// <param name="descriptorPath">The original descriptor.</param>
    /// <param name="resultPath">The terminal result.</param>
    /// <param name="cancellationToken">The operation cancellation.</param>
    /// <returns>The completed validation, or a stable refusal.</returns>
    /// <exception cref="CandidatePolicyException">A named policy prerequisite is not satisfied.</exception>
    /// <exception cref="ArgumentNullException">A required collaborator is absent.</exception>
    public static async Task ValidateAcceptanceAsync(CandidateGateClient gate, string requestPath, string descriptorPath, string resultPath, CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(gate);
        CandidatePolicyBinding authority = await gate.ResolveAsync(requestPath, cancellationToken).ConfigureAwait(false);
        TestEnvironmentContractReadResult descriptor = TestEnvironmentContractReader.ReadDescriptor(descriptorPath, cancellationToken);
        TestEnvironmentContractReadResult result = TestEnvironmentContractReader.ReadResult(resultPath, cancellationToken);
        if (!descriptor.IsValid || !result.IsValid)
        {
            ValidateRawPolicy(descriptorPath, cancellationToken);
            ValidateRawPolicy(resultPath, cancellationToken);
            throw new CandidatePolicyException("contract-invalid");
        }

        JsonElement bindings = result.Document!.Value.GetProperty("bindings");
        await gate.VerifyExecutionAsync(authority, bindings.GetProperty("environment").GetProperty("executionContext"), cancellationToken).ConfigureAwait(false);

        JsonElement tool = bindings.GetProperty("tool");
        JsonElement catalog = bindings.GetProperty("environment").GetProperty("catalog");
        if (!Populated(tool) || !catalog.TryGetProperty("commit", out JsonElement commit))
        {
            throw new CandidatePolicyException("tool-qualification-required");
        }

        (ToolReferences? references, CandidateSuiteEnrollment? suite) = await ToolQualification.ResolveAsync(gate, S(tool, "version"), S(tool, "contentIdentity"), commit.GetString(), null, authority, cancellationToken).ConfigureAwait(false);
        if (references is null || S(tool, "name") != ExecutingToolIdentity.Name
            || !Matches("buildsAdoption", references.Adoption) || !Matches("integrationQualification", references.Integration)
            || !Matches("platformAcceptance", references.Acceptance))
        {
            throw new CandidatePolicyException("tool-qualification-authentication-unavailable");
        }

        bool Matches(string kind, string reference) => tool.GetProperty(kind) is JsonElement qualification && Populated(qualification)
            && S(qualification, "referenceId") == reference && S(qualification, "toolVersion") == S(tool, "version")
            && S(qualification, "toolContentIdentity") == S(tool, "contentIdentity")
            && S(qualification, "policyId") == TestEnvironmentContractReader.PolicyId;

        CandidatePolicyBinding current = await gate.ResolveAsync(requestPath, cancellationToken).ConfigureAwait(false);
        if (!Equal(current.Decision, authority.Decision))
        {
            throw new CandidatePolicyException("decision-producer-mismatch");
        }

        if (authority.Artifacts is not { Count: > 0 })
        {
            throw new CandidatePolicyException("candidate-build-inventory-required");
        }

        ValidateEvidence(authority, descriptor.Document!.Value, result.Document.Value);
        foreach (JsonElement row in bindings.GetProperty("artifacts").GetProperty("expected").GetProperty("items").EnumerateArray())
        {
            string id = S(row, "artifactId");
            if (gate.ArtifactContentIdentities?.GetValueOrDefault(id) != S(row, "contentIdentity"))
            {
                throw CandidatePolicyException.Artifact(id, "candidate-producer-proof-required");
            }
        }

        if (gate.ArtifactEvidenceIdentity != CandidateArtifactMap.EvidenceIdentity(bindings))
        {
            throw new CandidatePolicyException("candidate-producer-proof-required");
        }

        if (gate.ArtifactContentIdentities!.Count != authority.Artifacts.Count)
        {
            throw CandidatePolicyException.Artifact(gate.ArtifactContentIdentities.Keys.FirstOrDefault(id => !authority.Artifacts.Any(a => a.Id == id)), "candidate-producer-proof-required");
        }

        CandidateObservation.Verify(gate, authority with { Suite = suite }, descriptor.Document.Value, result.Document.Value);
    }

    /// <summary>Compares existing v1 representations and refuses missing or contradictory evidence.</summary>
    /// <param name="authority">The fresh authenticated original decision.</param>
    /// <param name="descriptor">The validated original descriptor.</param>
    /// <param name="result">The validated terminal result.</param>
    /// <exception cref="CandidatePolicyException">A named policy prerequisite is not satisfied.</exception>
    /// <exception cref="ArgumentNullException">A required collaborator is absent.</exception>
    public static void ValidateEvidence(CandidatePolicyBinding authority, JsonElement descriptor, JsonElement result)
    {
        ArgumentNullException.ThrowIfNull(authority);
        try
        {
            if (S(descriptor, "policyId") != TestEnvironmentContractReader.PolicyId || S(result, "policyId") != TestEnvironmentContractReader.PolicyId)
            {
                throw new CandidatePolicyException("exact-policy-required");
            }

            JsonElement before = descriptor.GetProperty("bindings");
            JsonElement after = result.GetProperty("bindings");
            JsonElement candidate = after.GetProperty("candidate");
            if (!Populated(candidate) || S(candidate, "classification") != "candidate")
            {
                throw new CandidatePolicyException("candidate-required-diagnostics-only");
            }

            ValidateLineage(after, authority);
            JsonElement run = after.GetProperty("run");
            if (!Equal(candidate, authority.Candidate) || !Equal(after.GetProperty("decision"), authority.Decision)
                || S(run, "runId") != authority.RunId || S(run, "attemptId") != authority.AttemptId || run.GetProperty("attemptSequence").GetInt32() != authority.AttemptSequence)
            {
                throw new CandidatePolicyException("decision-producer-mismatch");
            }

            if (_immutableFields.Any(field => !Equal(before.GetProperty(field), after.GetProperty(field))))
            {
                throw new CandidatePolicyException("descriptor-result-disagreement");
            }

            JsonElement environment = after.GetProperty("environment");
            JsonElement priorEnvironment = before.GetProperty("environment");
            if (_environmentFields.Any(field => !Equal(priorEnvironment.GetProperty(field), environment.GetProperty(field))))
            {
                throw new CandidatePolicyException("descriptor-result-disagreement");
            }

            JsonElement priorDeadlines = before.GetProperty("deadlines");
            JsonElement currentDeadlines = after.GetProperty("deadlines");
            if (!EqualDeadline(priorDeadlines.GetProperty("startup"), currentDeadlines.GetProperty("startup"))
                || !EqualDeadline(priorDeadlines.GetProperty("execution"), currentDeadlines.GetProperty("execution")))
            {
                throw new CandidatePolicyException("descriptor-result-disagreement");
            }

            ValidateStartupDeclarations(priorEnvironment.GetProperty("startupTasks"), environment.GetProperty("startupTasks"));
            ValidateHoldProgression(before.GetProperty("attachments"), after.GetProperty("attachments"));
            ValidateSelection(authority, S(candidate, "moduleId"), S(environment, "mode"), environment.GetProperty("executionContext"));
            if (S(result.GetProperty("terminal"), "outcome") != "passed")
            {
                throw new CandidatePolicyException("passed-outcome-required");
            }

            // A passed run measured its startup; execution timing is either measured or explicitly undeclared.
            if (!Populated(currentDeadlines.GetProperty("startup")) || S(currentDeadlines.GetProperty("execution"), "state") is not ("populated" or "not-declared"))
            {
                throw new CandidatePolicyException("passing-duration-required");
            }

            ValidatePassingDuration(currentDeadlines.GetProperty("startup"));
            ValidatePassingDuration(currentDeadlines.GetProperty("execution"));
            JsonElement readiness = environment.GetProperty("readiness");
            JsonElement tasks = environment.GetProperty("startupTasks");
            if (!Populated(readiness) || S(readiness, "status") != "ready" || !Populated(tasks)
                || tasks.GetProperty("tasks").EnumerateArray().Any(task => task.GetProperty("required").GetBoolean() && S(task, "status") != "passed")
                || !Populated(environment.GetProperty("isolation")) || !environment.GetProperty("composition").TryGetProperty("contentIdentity", out _)
                || !environment.GetProperty("catalog").TryGetProperty("commit", out _) || environment.GetProperty("resources").ValueKind != JsonValueKind.Array
                || environment.GetProperty("resources").GetArrayLength() == 0
                || readiness.GetProperty("resources").GetArrayLength() != environment.GetProperty("resources").GetArrayLength()
                || readiness.GetProperty("resources").EnumerateArray().Any(resource => S(resource, "status") != "ready"))
            {
                throw new CandidatePolicyException("ready-owned-environment-required");
            }

            if (S(run, "role") == "attached")
            {
                JsonElement holds = after.GetProperty("attachments");
                if (!Populated(holds) || !holds.GetProperty("holds").EnumerateArray().Any(hold => S(hold, "attachedRunId") == authority.RunId && S(hold, "ownerRunId") == S(run, "ownerRunId") && S(hold, "environmentId") == S(run, "environmentId")))
                {
                    throw new CandidatePolicyException("same-ci-job-required");
                }
            }

            JsonElement artifacts = after.GetProperty("artifacts");
            JsonElement original = before.GetProperty("artifacts").GetProperty("expected");
            JsonElement terminal = artifacts.GetProperty("expected");
            if (!Equal(original, terminal))
            {
                JsonElement[] left = Populated(original) ? [.. original.GetProperty("items").EnumerateArray()] : [];
                JsonElement[] right = Populated(terminal) ? [.. terminal.GetProperty("items").EnumerateArray()] : [];
                int index = left.Zip(right).TakeWhile(pair => Equal(pair.First, pair.Second)).Count();
                JsonElement[] differing = index < left.Length ? left : right;
                string id = index < differing.Length ? S(differing[index], "artifactId") : S(candidate, "moduleId");
                throw CandidatePolicyException.Artifact(id, "descriptor-result-disagreement");
            }

            ValidateArtifacts(authority, before.GetProperty("artifacts"), artifacts);
            JsonElement suite = after.GetProperty("suite");
            if (!Equal(before.GetProperty("suite").GetProperty("declared"), suite.GetProperty("declared")))
            {
                throw new CandidatePolicyException("descriptor-result-disagreement");
            }

            ValidateSuite(suite);
            JsonElement tool = after.GetProperty("tool");
            if (!Populated(tool))
            {
                throw new CandidatePolicyException("tool-qualification-required");
            }

            foreach (string field in _qualifications)
            {
                JsonElement qualification = tool.GetProperty(field);
                if (!Populated(qualification) || S(qualification, "toolVersion") != S(tool, "version")
                    || S(qualification, "toolContentIdentity") != S(tool, "contentIdentity") || S(qualification, "policyId") != TestEnvironmentContractReader.PolicyId)
                {
                    throw new CandidatePolicyException("tool-qualification-required");
                }
            }
        }
        catch (Exception exception) when (exception is KeyNotFoundException or InvalidOperationException or FormatException)
        {
            throw new CandidatePolicyException("required-proof-unavailable");
        }
    }

    /// <summary>Refuses foreign evidence, including evidence for unchanged modules.</summary>
    /// <param name="bindings">The claimed result bindings.</param>
    /// <param name="authority">The independently authenticated producer.</param>
    /// <exception cref="CandidatePolicyException">A named policy prerequisite is not satisfied.</exception>
    /// <exception cref="ArgumentNullException">A required collaborator is absent.</exception>
    public static void ValidateLineage(JsonElement bindings, CandidatePolicyBinding authority)
    {
        ArgumentNullException.ThrowIfNull(authority);
        JsonElement lineage = bindings.GetProperty("reuseLineage");
        if (!Populated(lineage) || lineage.GetProperty("reuseAllowed").GetBoolean() || lineage.GetProperty("sourceRunIds").GetArrayLength() != 0
            || lineage.GetProperty("sourceDecisionIds").GetArrayLength() != 0)
        {
            throw new CandidatePolicyException("no-cross-decision-reuse");
        }

        if (S(lineage, "producingRunId") != authority.RunId || S(lineage, "producingDecisionId") != S(authority.Decision, "requestId"))
        {
            throw new CandidatePolicyException("lineage-producer-mismatch");
        }
    }

    /// <summary>Requires disposable Linux GitHub-hosted CI, independently authenticated by the gate client.</summary>
    /// <param name="context">The actual or recorded execution context.</param>
    /// <exception cref="CandidatePolicyException">A named policy prerequisite is not satisfied.</exception>
    public static void RequireCi(JsonElement context)
    {
        if (S(context, "kind") != "ci")
        {
            throw new CandidatePolicyException("local-diagnostics-only");
        }

        if (S(context, "runnerKind") != "github-hosted" || S(context, "operatingSystem") != "Linux" || !context.GetProperty("disposable").GetBoolean())
        {
            throw new CandidatePolicyException("github-hosted-linux-required");
        }
    }

    /// <summary>Reconciles the issued inventory with original and terminal observations.</summary>
    /// <param name="authority">The trusted selection.</param>
    /// <param name="prior">Descriptor artifact bindings.</param>
    /// <param name="artifacts">Result artifact bindings.</param>
    /// <param name="final">Require full coverage after the last selected profile.</param>
    /// <exception cref="CandidatePolicyException">An artifact or consumer is missing or changed.</exception>
    internal static void ValidateArtifacts(CandidatePolicyBinding authority, JsonElement prior, JsonElement artifacts, bool final = true)
    {
        JsonElement expected = artifacts.GetProperty("expected");
        JsonElement loaded = artifacts.GetProperty("loaded");
        string module = S(authority.Candidate, "moduleId");
        Dictionary<string, JsonElement> items = [with(StringComparer.OrdinalIgnoreCase)];
        if (Populated(expected))
        {
            foreach (JsonElement item in expected.GetProperty("items").EnumerateArray())
            {
                string id = S(item, "artifactId");
                CandidateArtifact? spec = authority.Artifacts?.FirstOrDefault(a => a.Id == id);
                CandidateCatalogPin? pin = spec?.Catalog;
                if (!items.TryAdd(id, item) || !ValidHash(item) || S(item, "configuration") != "Release"
                    || (authority.Artifacts is not null && (spec is null || spec.Version != S(item, "version") || spec.Kind != S(item, "kind")))
                    || S(item, "moduleId") != (pin?.ModuleId ?? module)
                    || S(item, "repository") != (pin?.Repository ?? S(authority.Candidate, "repository"))
                    || S(item, "committedRevision") != (pin?.CommittedRevision ?? S(authority.Candidate, "committedRevision"))
                    || (pin is not null && (pin.ModuleId == module || pin.ContentIdentity != S(item, "contentIdentity"))))
                {
                    throw CandidatePolicyException.Artifact(id);
                }
            }
        }

        if (authority.Artifacts?.FirstOrDefault(spec => !items.ContainsKey(spec.Id)) is { } missing)
        {
            throw CandidatePolicyException.Artifact(missing.Id, "artifact-identities-required");
        }

        if (items.Count == 0 || !Populated(loaded) || loaded.GetProperty("items").GetArrayLength() == 0)
        {
            throw CandidatePolicyException.Artifact(items.Keys.FirstOrDefault() ?? module, "artifact-identities-required");
        }

        HashSet<(string Id, string Consumer, string Kind)> seen = [];
        foreach (JsonElement observation in loaded.GetProperty("items").EnumerateArray())
        {
            string id = S(observation, "artifactId");
            string consumer = S(observation, "consumerId");
            string kind = S(observation, "consumerKind");
            CandidateArtifact? spec = authority.Artifacts?.FirstOrDefault(a => a.Id == id);
            if (!items.TryGetValue(id, out JsonElement item) || !SameArtifact(observation, item)
                || !seen.Add((id, consumer, kind)) || !_consumers.Contains(kind, StringComparer.Ordinal)
                || (spec is not null && spec.Consumers.GetValueOrDefault(consumer) != kind))
            {
                throw CandidatePolicyException.Artifact(id);
            }
        }

        JsonElement earlier = prior.GetProperty("loaded");
        if (Populated(earlier))
        {
            HashSet<(string, string, string)> previous = [];
            foreach (JsonElement observation in earlier.GetProperty("items").EnumerateArray())
            {
                string id = S(observation, "artifactId");
                (string, string, string) key = (id, S(observation, "consumerId"), S(observation, "consumerKind"));
                if (!previous.Add(key) || !seen.Contains(key) || !SameArtifact(observation, items[id]))
                {
                    throw CandidatePolicyException.Artifact(id);
                }
            }
        }

        if (!final)
        {
            return;
        }

        foreach ((string id, JsonElement item) in items)
        {
            CandidateArtifact? spec = authority.Artifacts?.FirstOrDefault(a => a.Id == id);
            if ((spec is not null && (spec.Consumers.Count == 0 || spec.Consumers.Any(pair => !seen.Contains((id, pair.Key, pair.Value)))))
                || (spec?.Catalog is null && RequiredConsumers(S(item, "kind")).Any(kind => !seen.Any(row => row.Id == id && row.Kind == kind))))
            {
                throw CandidatePolicyException.Artifact(id);
            }
        }

        if (!items.Values.Any(item => S(item, "moduleId") == module)
            || _consumers.Any(kind => !seen.Any(row => row.Kind == kind && S(items[row.Id], "moduleId") == module)))
        {
            throw CandidatePolicyException.Artifact(module);
        }
    }

    private static string[] RequiredConsumers(string kind) => kind switch
    {
        "server" or "extension" or "service" => ["composed-host"],
        "tool" => ["mcpcli"],
        "test" => ["tests"],
        _ => _consumers,
    };

    private static void ValidateSuite(JsonElement suite)
    {
        JsonElement declared = suite.GetProperty("declared");
        JsonElement completion = suite.GetProperty("completion");
        if (!Populated(declared) || !Populated(completion))
        {
            throw new CandidatePolicyException("complete-required-suite-proof-required");
        }

        string[] required = [.. declared.GetProperty("requiredTestIds").EnumerateArray().Select(test => test.GetString()!)];
        JsonElement[] tests = [.. completion.GetProperty("tests").EnumerateArray()];
        JsonElement counts = completion.GetProperty("counts");
        HashSet<string> remaining = [with(StringComparer.Ordinal)];
        if (required.FirstOrDefault(id => !remaining.Add(id)) is { } duplicate)
        {
            throw CandidatePolicyException.Artifact(duplicate, "complete-required-suite-proof-required");
        }

        foreach (JsonElement test in tests)
        {
            string id = S(test, "testId");
            if (!remaining.Remove(id) || S(test, "outcome") != "passed")
            {
                throw CandidatePolicyException.Artifact(id, "complete-required-suite-proof-required");
            }
        }

        if (remaining.Count > 0)
        {
            throw CandidatePolicyException.Artifact(remaining.First(), "complete-required-suite-proof-required");
        }

        if (required.Length == 0
            || S(declared, "suiteContentIdentity") != S(completion, "executedSuiteContentIdentity") || S(declared, "configurationContentIdentity") != S(completion, "executedConfigurationContentIdentity")
            || S(declared, "requiredTestSetContentIdentity") != S(completion, "requiredTestSetContentIdentity")
            || _countFields.Any(field => counts.GetProperty(field).GetInt32() != required.Length)
            || counts.GetProperty("failed").GetInt32() != 0 || counts.GetProperty("skipped").GetInt32() != 0)
        {
            throw new CandidatePolicyException("complete-required-suite-proof-required");
        }
    }

    private static bool ValidHash(JsonElement row) => row.TryGetProperty("contentIdentity", out JsonElement value)
        && value.ValueKind == JsonValueKind.String && value.GetString() is { Length: 71 } hash
        && hash.StartsWith("sha256:", StringComparison.Ordinal) && hash[7..].All(char.IsAsciiHexDigitLower);

    private static bool SameArtifact(JsonElement left, JsonElement right) => ValidHash(left) && S(left, "artifactId") == S(right, "artifactId")
        && S(left, "moduleId") == S(right, "moduleId") && S(left, "contentIdentity") == S(right, "contentIdentity");

    private static void ValidateStartupDeclarations(JsonElement before, JsonElement after)
    {
        if (Populated(before) != Populated(after))
        {
            throw new CandidatePolicyException("descriptor-result-disagreement");
        }

        if (!Populated(before))
        {
            return;
        }

        JsonElement[] original = [.. before.GetProperty("tasks").EnumerateArray()];
        JsonElement[] current = [.. after.GetProperty("tasks").EnumerateArray()];
        if (original.Length != current.Length || original.Any(task => current.Count(item => S(item, "taskId") == S(task, "taskId") && item.GetProperty("required").GetBoolean() == task.GetProperty("required").GetBoolean()) != 1))
        {
            throw new CandidatePolicyException("descriptor-result-disagreement");
        }
    }

    private static void ValidateHoldProgression(JsonElement before, JsonElement after)
    {
        if (!Populated(before))
        {
            return;
        }

        if (!Populated(after))
        {
            throw new CandidatePolicyException("descriptor-result-disagreement");
        }

        JsonElement[] current = [.. after.GetProperty("holds").EnumerateArray()];
        foreach (JsonElement prior in before.GetProperty("holds").EnumerateArray())
        {
            JsonElement[] matching = [.. current.Where(item => S(item, "originalAttachmentRequestId") == S(prior, "originalAttachmentRequestId"))];
            if (matching.Length != 1)
            {
                throw new CandidatePolicyException("descriptor-result-disagreement");
            }

            JsonObject original = JsonNode.Parse(prior.GetRawText())!.AsObject();
            JsonObject observed = JsonNode.Parse(matching[0].GetRawText())!.AsObject();
            if (S(prior.GetProperty("end"), "state") == "ended" && !Equal(prior.GetProperty("end"), matching[0].GetProperty("end")))
            {
                throw new CandidatePolicyException("descriptor-result-disagreement");
            }

            _ = original.Remove("end");
            _ = observed.Remove("end");
            if (!JsonNode.DeepEquals(original, observed))
            {
                throw new CandidatePolicyException("descriptor-result-disagreement");
            }
        }
    }

    private static void ValidatePassingDuration(JsonElement deadline)
    {
        if (Populated(deadline) && !deadline.TryGetProperty("actualDurationSeconds", out _))
        {
            throw new CandidatePolicyException("passing-duration-required");
        }

        if (deadline.TryGetProperty("actualDurationSeconds", out JsonElement actual) && deadline.TryGetProperty("effectiveSeconds", out JsonElement budget)
            && actual.GetDouble() > budget.GetDouble())
        {
            throw new CandidatePolicyException("passing-deadline-exceeded");
        }
    }

    private static void ValidateRawPolicy(string path, CancellationToken cancellationToken)
    {
        try
        {
            using FileStream stream = SelectedNativeTestReport.OpenWithoutBlocking(path, respectSharing: true);
            if (!stream.CanSeek || stream.Length > TestEnvironmentContractReader.MaximumDocumentBytes)
            {
                return;
            }

            byte[] bytes = new byte[checked((int)stream.Length)];
            stream.ReadExactly(bytes);
            cancellationToken.ThrowIfCancellationRequested();
            int offset = bytes.Length >= 3 && bytes[0] == 0xEF && bytes[1] == 0xBB && bytes[2] == 0xBF ? 3 : 0;
            using JsonDocument document = JsonDocument.Parse(new UTF8Encoding(false, true).GetString(bytes, offset, bytes.Length - offset), new JsonDocumentOptions { MaxDepth = TestEnvironmentContractReader.MaximumDepth });
            JsonElement root = document.RootElement;
            if (JsonDuplicatePropertyValidator.FindDuplicateProperty(root) is not null)
            {
                return;
            }

            if (!root.TryGetProperty("policyId", out JsonElement policy) || policy.ValueKind != JsonValueKind.String || policy.GetString() != TestEnvironmentContractReader.PolicyId)
            {
                throw new CandidatePolicyException("exact-policy-required");
            }

            if (root.TryGetProperty("bindings", out JsonElement bindings) && bindings.TryGetProperty("reuseLineage", out JsonElement lineage)
                && ((lineage.TryGetProperty("reuseAllowed", out JsonElement allowed) && allowed.ValueKind == JsonValueKind.True)
                    || (lineage.TryGetProperty("sourceRunIds", out JsonElement runs) && runs.ValueKind == JsonValueKind.Array && runs.GetArrayLength() > 0)
                    || (lineage.TryGetProperty("sourceDecisionIds", out JsonElement decisions) && decisions.ValueKind == JsonValueKind.Array && decisions.GetArrayLength() > 0)))
            {
                throw new CandidatePolicyException("no-cross-decision-reuse");
            }

            if (bindings.TryGetProperty("suite", out JsonElement suite))
            {
                foreach (string field in new[] { "declared", "completion" })
                {
                    if (suite.TryGetProperty(field, out JsonElement section) && section.TryGetProperty(field == "declared" ? "requiredTestIds" : "tests", out JsonElement list))
                    {
                        HashSet<string> ids = [with(StringComparer.Ordinal)];
                        foreach (JsonElement row in list.EnumerateArray())
                        {
                            string id = field == "declared" ? row.GetString()! : S(row, "testId");
                            if (!ids.Add(id))
                            {
                                throw CandidatePolicyException.Artifact(id, "complete-required-suite-proof-required");
                            }
                        }
                    }
                }
            }

            if (bindings.TryGetProperty("artifacts", out JsonElement artifacts))
            {
                foreach (JsonProperty section in artifacts.EnumerateObject())
                {
                    if (section.Name is not ("expected" or "loaded") || !section.Value.TryGetProperty("items", out JsonElement items))
                    {
                        continue;
                    }

                    JsonElement row = items.EnumerateArray().FirstOrDefault(item => !ValidHash(item));
                    if (row.ValueKind == JsonValueKind.Object)
                    {
                        throw CandidatePolicyException.Artifact(row.TryGetProperty("artifactId", out JsonElement id) ? id.GetString() : null, "artifact-identities-required");
                    }
                }
            }
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException or ArgumentException or NotSupportedException or JsonException or InvalidOperationException or KeyNotFoundException)
        {
            // Raw inspection only names policy refusals; invalid documents still fail the strict reader.
        }
    }

    private static bool EqualDeadline(JsonElement left, JsonElement right)
    {
        JsonObject prior = JsonNode.Parse(left.GetRawText())!.AsObject();
        JsonObject current = JsonNode.Parse(right.GetRawText())!.AsObject();
        _ = prior.Remove("actualDurationSeconds");
        _ = current.Remove("actualDurationSeconds");
        return JsonNode.DeepEquals(prior, current);
    }

    private static string S(JsonElement value, string field) => value.GetProperty(field).GetString()!;

    private static bool Populated(JsonElement value) => S(value, "state") == "populated";

    private static bool Equal(JsonElement left, JsonElement right) => JsonNode.DeepEquals(JsonNode.Parse(left.GetRawText()), JsonNode.Parse(right.GetRawText()));
}