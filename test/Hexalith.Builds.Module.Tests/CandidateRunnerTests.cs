// <copyright file="CandidateRunnerTests.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.ModuleTool.Tests;

using System.Text.Json;
using System.Text.Json.Nodes;

using Hexalith.Builds.ModuleTool.Cli;
using Hexalith.Builds.Tooling.CandidatePolicy;
using Hexalith.Builds.Tooling.Diagnostics;
using Hexalith.Builds.Tooling.Runtime;
using Hexalith.Builds.Tooling.TestEnvironment;

using Shouldly;

using Xunit;

/// <summary>Verifies durable runner/writer and public command candidate bindings.</summary>
[Collection(nameof(PlatformManifestTestGrouping))]
public sealed partial class CandidateRunnerTests
{
    private static readonly string[] _consumers = ["composed-host", "mcpcli", "tests"];
    private static readonly string[] _required = ["test-1"];

    /// <summary>Declared/loaded identities and suites must agree even when a result says passed.</summary>
    /// <param name="scenario">The inconsistent or missing evidence.</param>
    /// <param name="condition">The named refusal.</param>
    /// <returns>The policy matrix assertions.</returns>
    /// <exception cref="ArgumentOutOfRangeException">The fixture scenario is unsupported.</exception>
    [Theory]
    [InlineData("baseline", "candidate-required-diagnostics-only")]
    [InlineData("policy", "exact-policy-required")]
    [InlineData("descriptor", "descriptor-result-disagreement")]
    [InlineData("producer", "decision-producer-mismatch")]
    [InlineData("loaded-missing", "artifact-identities-required")]
    [InlineData("loaded-mismatch", "artifact-identity-mismatch")]
    [InlineData("wrong-suite", "complete-required-suite-proof-required")]
    [InlineData("skipped", "complete-required-suite-proof-required")]
    [InlineData("empty", "complete-required-suite-proof-required")]
    [InlineData("counts", "complete-required-suite-proof-required")]
    [InlineData("tool", "tool-qualification-required")]
    [InlineData("cancelled", "passed-outcome-required")]
    public async Task PassingLabelCannotOverrideMissingOrMismatchedProofAsync(string scenario, string condition)
    {
        using CandidateGateFixture fixture = new();
        CandidatePolicyBinding binding = await fixture.Gate.ResolveAsync(fixture.Sign(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        (JsonObject descriptor, JsonObject result) = Evidence(binding, fixture.Context);
        JsonNode after = result["bindings"]!;
        switch (scenario)
        {
            case "baseline":
                after["candidate"] = JsonSerializer.SerializeToNode(new { state = "populated", classification = "baseline-only", reason = "diagnostic" });
                break;
            case "policy":
                result["policyId"] = "another-policy";
                break;
            case "descriptor":
                descriptor["bindings"]!["run"]!["environmentId"] = "another-environment";
                break;
            case "producer":
                after["decision"]!["producingRunId"] = "another-run";
                break;
            case "loaded-missing":
                after["artifacts"]!["loaded"] = JsonSerializer.SerializeToNode(new { state = "not-yet-populated" });
                break;
            case "loaded-mismatch":
                after["artifacts"]!["loaded"]!["items"]![0]!["contentIdentity"] = "sha256:" + new string('8', 64);
                break;
            case "wrong-suite":
                after["suite"]!["completion"]!["executedSuiteContentIdentity"] = "sha256:" + new string('8', 64);
                break;
            case "skipped":
                after["suite"]!["completion"]!["tests"]![0]!["outcome"] = "skipped";
                break;
            case "empty":
                after["suite"]!["declared"]!["requiredTestIds"] = new JsonArray();
                descriptor["bindings"]!["suite"]!["declared"] = after["suite"]!["declared"]!.DeepClone();
                break;
            case "counts":
                after["suite"]!["completion"]!["counts"]!["completed"] = 0;
                break;
            case "tool":
                after["tool"] = JsonSerializer.SerializeToNode(new { state = "not-yet-populated" });
                descriptor["bindings"]!["tool"] = after["tool"]!.DeepClone();
                break;
            case "cancelled":
                result["terminal"]!["outcome"] = "cancelled";
                break;
            default:
                throw new ArgumentOutOfRangeException(nameof(scenario));
        }

        Should.Throw<CandidatePolicyException>(() => CandidatePolicyValidator.ValidateEvidence(binding, JsonSerializer.SerializeToElement(descriptor), JsonSerializer.SerializeToElement(result))).Condition.ShouldBe(condition);
    }

    /// <summary>A second artifact cannot cover a missing consumer or overwrite an earlier observation.</summary>
    /// <param name="fault">The inconsistent proof.</param>
    /// <returns>The named artifact refusal.</returns>
    /// <exception cref="ArgumentOutOfRangeException">Unknown case.</exception>
    [Theory]
    [InlineData("missing-consumer")]
    [InlineData("changed-load")]
    [InlineData("duplicate")]
    [InlineData("catalog")]
    [InlineData("descriptor-drift")]
    [InlineData("wrong-revision")]
    public async Task RefusesIncompleteArtifactProofAsync(string fault)
    {
        using CandidateGateFixture fixture = new();
        CandidatePolicyBinding binding = await fixture.Gate.ResolveAsync(fixture.Sign(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        (JsonObject descriptor, JsonObject result) = Evidence(binding, fixture.Context);
        JsonNode artifacts = result["bindings"]!["artifacts"]!;
        JsonArray expected = artifacts["expected"]!["items"]!.AsArray();
        JsonArray loaded = artifacts["loaded"]!["items"]!.AsArray();
        JsonNode extra = expected[0]!.DeepClone();
        extra["artifactId"] = "Orders.Contracts";
        expected.Add(extra);
        foreach (JsonNode? item in loaded.ToArray())
        {
            JsonNode copy = item!.DeepClone();
            copy["artifactId"] = "Orders.Contracts";
            loaded.Add(copy);
        }

        switch (fault)
        {
            case "missing-consumer":
                loaded.RemoveAt(3);
                break;
            case "duplicate":
                loaded.Add(loaded[3]!.DeepClone());
                break;
            case "changed-load":
                descriptor["bindings"]!["artifacts"]!["loaded"] = artifacts["loaded"]!.DeepClone();
                descriptor["bindings"]!["artifacts"]!["loaded"]!["items"]![3]!["contentIdentity"] = "sha256:" + new string('8', 64);
                break;
            case "catalog":
                extra["moduleId"] = "other";
                foreach (JsonNode? item in loaded.Skip(3))
                {
                    item!["moduleId"] = "other";
                }

                break;
            case "descriptor-drift":
                break;
            case "wrong-revision":
                extra["committedRevision"] = new string('b', 40);
                break;
            default:
                throw new ArgumentOutOfRangeException(nameof(fault));
        }

        descriptor["bindings"]!["artifacts"]!["expected"] = artifacts["expected"]!.DeepClone();
        if (fault == "descriptor-drift")
        {
            extra["contentIdentity"] = "sha256:" + new string('8', 64);
        }

        Should.Throw<CandidatePolicyException>(() => CandidatePolicyValidator.ValidateEvidence(binding, JsonSerializer.SerializeToElement(descriptor), JsonSerializer.SerializeToElement(result))).Message.ShouldContain("Orders.Contracts");
    }

    /// <summary>Even a complete, reader-valid fixture cannot authenticate its own tool qualification references.</summary>
    /// <returns>The explicit acceptance refusal without claiming live qualification.</returns>
    /// <param name="release">Whether the gate selected main dispatch.</param>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task CompleteFixtureStillRequiresAuthenticToolQualificationAsync(bool release)
    {
        using CandidateGateFixture fixture = new();
        if (release)
        {
            UseReleaseDispatch(fixture);
        }

        string request = fixture.Sign();
        CandidatePolicyBinding binding = await fixture.Gate.ResolveAsync(request, TestContext.Current.CancellationToken).ConfigureAwait(true);
        (JsonObject descriptor, JsonObject result) = Evidence(binding, fixture.Context);
        CandidatePolicyValidator.ValidateEvidence(binding, JsonSerializer.SerializeToElement(descriptor), JsonSerializer.SerializeToElement(result));
        using PlatformManifestTestWorkspace workspace = new();
        string environmentPath = Path.Combine(workspace.Root, "descriptor.json");
        string resultPath = Path.Combine(workspace.Root, "result.json");
        await File.WriteAllTextAsync(environmentPath, descriptor.ToJsonString(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        await File.WriteAllTextAsync(resultPath, result.ToJsonString(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        TestEnvironmentContractReader.ReadDescriptor(environmentPath, TestContext.Current.CancellationToken).IsValid.ShouldBeTrue();
        TestEnvironmentContractReader.ReadResult(resultPath, TestContext.Current.CancellationToken).IsValid.ShouldBeTrue();
        CandidatePolicyException refusal = await Should.ThrowAsync<CandidatePolicyException>(() => CandidatePolicyValidator.ValidateAcceptanceAsync(fixture.Gate, request, environmentPath, resultPath, TestContext.Current.CancellationToken)).ConfigureAwait(true);
        refusal.Condition.ShouldBe("tool-qualification-authentication-unavailable");
        JsonElement bindings = JsonSerializer.SerializeToElement(result["bindings"]);
        string hash = bindings.GetProperty("artifacts").GetProperty("expected").GetProperty("items")[0].GetProperty("contentIdentity").GetString()!;
        CandidateGateConfiguration enrolled = fixture.Configuration with
        {
            Artifacts = [new("Orders", "contracts", "1.0.0", _consumers.ToDictionary(c => c, StringComparer.Ordinal), "Orders.csproj", null)],
            ArtifactContentIdentities = new Dictionary<string, string>(StringComparer.Ordinal) { ["Orders"] = hash },
            ArtifactEvidenceIdentity = CandidateArtifactMap.EvidenceIdentity(bindings),
        };
        CandidateGateClient gate = new(fixture.Client, enrolled, "fixture-read-token") { ConsumerTokenRequestOverride = fixture.Gate.ConsumerTokenRequestOverride };
        CandidatePolicyException unavailable = await Should.ThrowAsync<CandidatePolicyException>(() => CandidatePolicyValidator.ValidateAcceptanceAsync(gate, request, environmentPath, resultPath, TestContext.Current.CancellationToken)).ConfigureAwait(true);
        unavailable.Condition.ShouldBe("tool-qualification-authentication-unavailable");
        CandidateGateClient wrong = new(fixture.Client, enrolled with { ArtifactContentIdentities = null }, "fixture-read-token") { ConsumerTokenRequestOverride = fixture.Gate.ConsumerTokenRequestOverride };
        CandidatePolicyException mismatch = await Should.ThrowAsync<CandidatePolicyException>(() => CandidatePolicyValidator.ValidateAcceptanceAsync(wrong, request, environmentPath, resultPath, TestContext.Current.CancellationToken)).ConfigureAwait(true);
        mismatch.Condition.ShouldBe("tool-qualification-authentication-unavailable");
        fixture.ConsumerProofMode = "replay";
        result["bindings"]!["suite"]!["completion"] = new JsonObject { ["state"] = "not-yet-populated" };
        await File.WriteAllTextAsync(resultPath, result.ToJsonString(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        CandidatePolicyException replay = await Should.ThrowAsync<CandidatePolicyException>(() => CandidatePolicyValidator.ValidateAcceptanceAsync(gate, request, environmentPath, resultPath, TestContext.Current.CancellationToken)).ConfigureAwait(true);
        replay.Condition.ShouldBe("issuer-authentication-required");
    }

    /// <summary>The actual descriptor writer and terminal writer preserve one issued attempt of either kind. Fixture execution grants no qualification.</summary>
    /// <param name="release">Whether the issued decision is a release dispatch rather than a PR merge.</param>
    /// <returns>The validated shared binding snapshots.</returns>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task DescriptorAndTerminalWritersPreserveSameIssuedCandidateAsync(bool release)
    {
        using PlatformManifestTestWorkspace workspace = new();
        (ModuleTestSelection selected, CompositionRunState original) = LocalRunLifecycleFixture.Create(workspace);
        using CandidateGateFixture fixture = new(module: selected.ModuleId);
        fixture.Payload["attemptSequence"] = 2;
        fixture.CurrentAttempt = 2;
        if (release)
        {
            UseReleaseDispatch(fixture);
        }

        CandidatePolicyBinding binding = await fixture.Gate.ResolveAsync(fixture.Sign(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        ExecutingToolIdentity originalTool = await ToolQualificationFixture.CaptureAsync(new ToolQualificationFixture().Connect(fixture, fixture.Configuration), workspace.Root).ConfigureAwait(true);
        CompositionRunPlan plan = CompositionTestFiles.CreatePlan(workspace.Root) with { RunId = binding.RunId, AttemptId = binding.AttemptId, CandidatePolicy = binding, SelectedTest = selected, ExecutingTool = originalTool };
        plan = await TestEnvironmentProvisioningFixture.PrepareAsync(plan, workspace.Save(), workspace.Root, new string('f', 40)).ConfigureAwait(true);
        plan = plan with { ExecutionTiming = ModuleTestExecutionTiming.Start(selected, DateTimeOffset.UtcNow) };
        CompositionReadiness ready = TestEnvironmentProvisioningFixture.Observe(new CompositionReadiness(CompositionReadiness.SupportedSchema, plan.RunId, new Uri("http://127.0.0.1:20012/"), null, [new("eventstore", "project", "Healthy")]), selected.ModuleId);
        using System.Diagnostics.Process host = new();
        CompositionRunSession session = new(plan, ready, "private-offline-fixture-key", host);
        string descriptorPath = await TestEnvironmentDescriptorWriter.WriteAsync(session, TestContext.Current.CancellationToken).ConfigureAwait(true);
        JsonElement descriptor = TestEnvironmentContractReader.ReadDescriptor(descriptorPath, TestContext.Current.CancellationToken).Document!.Value;
        CompositionRunState state = original with { RunId = plan.RunId, AttemptId = plan.AttemptId, EnvironmentId = plan.EnvironmentId, CandidatePolicy = binding, ExecutingTool = originalTool };
        ModuleTestRunRecord record = new(plan.RunId, plan.RunId, selected, null, null, null, null, null, false, ready.Resources, "passed", ToolOutcome.Passed(), DateTimeOffset.UtcNow, "unknown", new([], [])) { EnvironmentBindings = descriptor.GetProperty("bindings") };
        string resultPath = await TestResultWriter.WriteAsync(Path.Combine(workspace.Root, "diagnostics"), state, record, TestContext.Current.CancellationToken).ConfigureAwait(true);
        JsonElement result = TestEnvironmentContractReader.ReadResult(resultPath, TestContext.Current.CancellationToken).Document!.Value;
        JsonElement executor = descriptor.GetProperty("bindings").GetProperty("tool");
        JsonElement.DeepEquals(executor, JsonSerializer.SerializeToElement(originalTool.ToContract())).ShouldBeTrue();
        executor.GetProperty("platformAcceptance").GetProperty("state").GetString().ShouldBe("populated");
        foreach (string field in new[] { "tool", "candidate", "decision", "reuseLineage", "run" })
        {
            JsonNode.DeepEquals(JsonNode.Parse(descriptor.GetProperty("bindings").GetProperty(field).GetRawText()), JsonNode.Parse(result.GetProperty("bindings").GetProperty(field).GetRawText())).ShouldBeTrue();
        }

        result.GetProperty("bindings").GetProperty("run").GetProperty("attemptSequence").GetInt32().ShouldBe(2);
        result.GetProperty("bindings").GetProperty("decision").GetProperty("kind").GetString().ShouldBe(release ? "release" : "pr-merge");
        result.GetProperty("bindings").GetProperty("candidate").TryGetProperty("pr", out _).ShouldBe(!release);
        record.QualificationCredit.ShouldBeFalse();
    }

    /// <summary>Partial startup persists issued candidate/attempts without inventing artifact or completion proof.</summary>
    /// <returns>The reader-valid partial snapshot and immutable binding assertions.</returns>
    [Fact]
    public async Task PartialStartupPreservesIssuedBindingsAndSequenceAsync()
    {
        using CandidateGateFixture fixture = new();
        fixture.CurrentAttempt = 2;
        fixture.Payload["attemptSequence"] = 2;
        CandidatePolicyBinding binding = await fixture.Gate.ResolveAsync(fixture.Sign(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        using PlatformManifestTestWorkspace workspace = new();
        (ModuleTestSelection selected, CompositionRunState original) = LocalRunLifecycleFixture.Create(workspace, "package");
        ExecutingToolIdentity originalTool = await ToolQualificationFixture.CaptureAsync(new ToolQualificationFixture().Connect(fixture, fixture.Configuration), workspace.Root).ConfigureAwait(true);
        CompositionRunState state = original with { ExecutingTool = originalTool, RunId = binding.RunId, AttemptId = binding.AttemptId, CandidatePolicy = binding, ExecutionContext = fixture.Context };
        ModuleTestRunRecord record = new(binding.RunId, binding.RunId, selected with { ModuleId = "orders" }, null, null, null, null, null, false, [], "failed", ToolOutcome.Passed().Fail(ToolPhase.Prerequisite, ToolFailureCategory.PrerequisiteUnavailable, "HXR014", ToolExitCode.PrerequisiteUnavailable), DateTimeOffset.UtcNow, "unknown", new([], [], true));
        string path = await TestResultWriter.WriteAsync(Path.Combine(workspace.Root, "diagnostics"), state, record, TestContext.Current.CancellationToken).ConfigureAwait(true);
        TestEnvironmentContractReadResult result = TestEnvironmentContractReader.ReadResult(path, TestContext.Current.CancellationToken);
        result.IsValid.ShouldBeTrue(string.Join(';', result.Diagnostics.Select(item => item.Message)));
        JsonElement bindings = result.Document!.Value.GetProperty("bindings");
        bindings.GetProperty("run").GetProperty("attemptSequence").GetInt32().ShouldBe(2);
        bindings.GetProperty("candidate").GetProperty("committedRevision").GetString().ShouldBe(CandidateGateFixture.Merge);
        bindings.GetProperty("decision").GetProperty("producingAttemptId").GetString().ShouldBe(binding.AttemptId);
        bindings.GetProperty("artifacts").GetProperty("loaded").GetProperty("state").GetString().ShouldBe("not-yet-populated");
        bindings.GetProperty("suite").GetProperty("completion").GetProperty("state").GetString().ShouldBe("not-yet-populated");
        JsonElement.DeepEquals(bindings.GetProperty("tool"), JsonSerializer.SerializeToElement(originalTool.ToContract())).ShouldBeTrue();
        ModuleTestRunRecord retry = record with { CleanupDisposition = "complete", CleanupAttemptId = CompositionRunPlanFactory.NewRunId(), RemainingResources = new([], []) };
        _ = await TestResultWriter.WriteAsync(Path.Combine(workspace.Root, "diagnostics"), state, retry, TestContext.Current.CancellationToken).ConfigureAwait(true);
        JsonElement retried = TestEnvironmentContractReader.ReadResult(path, TestContext.Current.CancellationToken).Document!.Value;
        JsonElement.DeepEquals(bindings.GetProperty("tool"), retried.GetProperty("bindings").GetProperty("tool")).ShouldBeTrue();
        JsonNode changed = JsonNode.Parse(bindings.GetRawText())!;
        changed["tool"]!["buildsAdoption"]!["referenceId"] = "replacement";
        _ = await Should.ThrowAsync<InvalidDataException>(() => TestResultWriter.WriteAsync(Path.Combine(workspace.Root, "diagnostics"), state, retry with { EnvironmentBindings = JsonSerializer.SerializeToElement(changed) }, TestContext.Current.CancellationToken)).ConfigureAwait(true);
        changed = JsonNode.Parse(bindings.GetRawText())!;
        changed["decision"]!["targetCommit"] = new string('d', 40);
        _ = await Should.ThrowAsync<InvalidDataException>(() => TestResultWriter.WriteAsync(Path.Combine(workspace.Root, "diagnostics"), state, record with { EnvironmentBindings = JsonSerializer.SerializeToElement(changed) }, TestContext.Current.CancellationToken)).ConfigureAwait(true);
        TestEnvironmentContractReader.ReadResult(path, TestContext.Current.CancellationToken).Document!.Value.GetProperty("terminal").GetProperty("outcome").GetString().ShouldBe("failed");
    }

    /// <summary>Public validation refetches current authority before considering saved descriptor/result JSON.</summary>
    /// <returns>The public named refusal and fresh API observation.</returns>
    [Fact]
    public async Task ValidateResultCommandRefetchesSupersedingAttemptAsync()
    {
        using CandidateGateFixture fixture = new();
        string request = fixture.Sign();
        _ = await fixture.Gate.ResolveAsync(request, TestContext.Current.CancellationToken).ConfigureAwait(true);
        fixture.CurrentAttempt = 2;
        CompositionEngineOptions options = new("unused", "unused") { CandidateGateClientOverride = fixture.Gate };
        StringWriter output = new();
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable lifetime = output.ConfigureAwait(true);
        int exit = await ModuleCommandApplication.InvokeAsync(["validate-result", "--candidate-request", request, "--environment", "unused.json", "--result", "unused.json", "--output", "json"], output, TextWriter.Null, TestContext.Current.CancellationToken, compositionOptions: options).ConfigureAwait(true);
        exit.ShouldBe((int)ToolExitCode.UsageOrManifest);
        output.ToString().ShouldContain("latest-issued-attempt-required");
        output.ToString().ShouldContain("HXP301");
    }

    /// <summary>The public test command refuses an authenticated but stale candidate before invoking its service-start boundary.</summary>
    /// <returns>The named pre-provisioning refusal and untouched startup hooks.</returns>
    [Fact]
    public async Task PublicCandidateCommandChecksCurrentStateBeforeStartupAsync()
    {
        using PlatformManifestTestWorkspace workspace = new();
        (ModuleTestSelection selected, _) = LocalRunLifecycleFixture.Create(workspace);
        using CandidateGateFixture fixture = new(module: selected.ModuleId);
        string request = fixture.Sign();
        fixture.ChangedHead = true;
        int starts = 0;
        CompositionEngineOptions options = new("unused-apphost", "unused-child")
        {
            CandidateGateClientOverride = fixture.Gate,
            SourceMapping = new Hexalith.Builds.Tooling.Workspace.SourceMapping(Hexalith.Builds.Tooling.Workspace.WorkspaceMode.Source, workspace.Root, "sample", [new("sample", "source", workspace.Root)], false),
            RootManifestCheckOverride = (_, _) => Task.FromResult(true),
            StateDirectory = Path.Combine(workspace.Root, "state"),
            WorkspaceRoot = Path.Combine(workspace.Root, "runs"),
            PlatformStartOverride = (_, _) =>
            {
                starts++;
                throw new InvalidOperationException("A stale candidate started services.");
            },
        };
        StringWriter output = new();
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable lifetime = output.ConfigureAwait(true);
        int exit = await ModuleCommandApplication.InvokeAsync(["test", "--manifest", workspace.Save(), "--profile", "verify", "--candidate-request", request, "--output", "json"], output, TextWriter.Null, TestContext.Current.CancellationToken, typeof(ModuleCommandApplication).Assembly.Location, options).ConfigureAwait(true);
        exit.ShouldBe((int)ToolExitCode.UsageOrManifest, output.ToString());
        output.ToString().ShouldContain("pr-binding-mismatch");
        starts.ShouldBe(0);
        Directory.Exists(options.StateDirectory).ShouldBeFalse();
        Directory.Exists(options.WorkspaceRoot).ShouldBeFalse();
    }

    /// <summary>Legacy candidates refuse before a service startup hook can run.</summary>
    /// <returns>The public pre-provisioning refusal.</returns>
    [Fact]
    public async Task CandidateRequestCannotUseLegacyRunnerContractAsync()
    {
        using PlatformManifestTestWorkspace workspace = new();
        string manifest = Path.Combine(workspace.Root, "legacy.json");
        await File.WriteAllTextAsync(manifest, "{\"schema\":\"hexalith.module-manifest.v1\"}", TestContext.Current.CancellationToken).ConfigureAwait(true);
        StringWriter output = new();
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable lifetime = output.ConfigureAwait(true);
        int exit = await ModuleCommandApplication.InvokeAsync(["test", "--manifest", manifest, "--profile", "full", "--candidate-request", "unsigned.json", "--output", "json"], output, TextWriter.Null, TestContext.Current.CancellationToken).ConfigureAwait(true);
        exit.ShouldBe((int)ToolExitCode.UsageOrManifest);
        output.ToString().ShouldContain("declared-candidate-suite-required");
    }

    /// <summary>Module aliases and ambiguous expected declarations cannot cover an absent candidate artifact.</summary>
    /// <param name="duplicate">Whether to create an ambiguous expected duplicate instead of a foreign alias.</param>
    /// <returns>The artifact identity refusal.</returns>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ExpectedArtifactCoverageUsesModuleAndContentAsync(bool duplicate)
    {
        using CandidateGateFixture fixture = new();
        CandidatePolicyBinding binding = await fixture.Gate.ResolveAsync(fixture.Sign(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        (JsonObject descriptor, JsonObject result) = Evidence(binding, fixture.Context);
        JsonArray expected = result["bindings"]!["artifacts"]!["expected"]!["items"]!.AsArray();
        JsonNode dependency = expected[0]!.DeepClone();
        if (duplicate)
        {
            dependency["contentIdentity"] = "sha256:" + new string('9', 64);
        }
        else
        {
            dependency["moduleId"] = "dependency";
            foreach (JsonNode? loaded in result["bindings"]!["artifacts"]!["loaded"]!["items"]!.AsArray())
            {
                loaded!["moduleId"] = "dependency";
            }
        }

        expected.Add(dependency);
        descriptor["bindings"]!["artifacts"]!["expected"] = result["bindings"]!["artifacts"]!["expected"]!.DeepClone();
        Should.Throw<CandidatePolicyException>(() => CandidatePolicyValidator.ValidateEvidence(binding, JsonSerializer.SerializeToElement(descriptor), JsonSerializer.SerializeToElement(result))).Condition.ShouldBe("artifact-identity-mismatch");
    }

    /// <summary>Startup declaration identity and requirement flags survive advancing observations.</summary>
    /// <param name="mutation">The altered declaration field, or observations only.</param>
    /// <returns>The immutable declaration assertions.</returns>
    [Theory]
    [InlineData("missing")]
    [InlineData("id")]
    [InlineData("required")]
    [InlineData("observations")]
    public async Task StartupDeclarationFieldsAreImmutableAsync(string mutation)
    {
        using CandidateGateFixture fixture = new();
        CandidatePolicyBinding binding = await fixture.Gate.ResolveAsync(fixture.Sign(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        (JsonObject descriptor, JsonObject result) = Evidence(binding, fixture.Context);
        JsonNode task = JsonSerializer.SerializeToNode(new { taskId = "required-startup", required = true, status = "pending", diagnosticIds = Array.Empty<string>() })!;
        descriptor["bindings"]!["environment"]!["startupTasks"]!["tasks"] = new JsonArray(task.DeepClone());
        task["status"] = "passed";
        result["bindings"]!["environment"]!["startupTasks"]!["tasks"] = new JsonArray(task);
        if (mutation == "missing")
        {
            result["bindings"]!["environment"]!["startupTasks"]!["tasks"] = new JsonArray();
        }
        else if (mutation == "id")
        {
            task["taskId"] = "replacement";
        }
        else if (mutation == "required")
        {
            task["required"] = false;
        }

        if (mutation == "observations")
        {
            CandidatePolicyValidator.ValidateEvidence(binding, JsonSerializer.SerializeToElement(descriptor), JsonSerializer.SerializeToElement(result));
        }
        else
        {
            Should.Throw<CandidatePolicyException>(() => CandidatePolicyValidator.ValidateEvidence(binding, JsonSerializer.SerializeToElement(descriptor), JsonSerializer.SerializeToElement(result))).Condition.ShouldBe("descriptor-result-disagreement");
        }
    }

    /// <summary>Existing attachment acceptance and expiry are immutable while ends and later holds may advance.</summary>
    /// <param name="mutation">The hold mutation or valid progression.</param>
    /// <returns>The hold binding assertions.</returns>
    [Theory]
    [InlineData("acceptedAt")]
    [InlineData("expiresAt")]
    [InlineData("requestedHoldSeconds")]
    [InlineData("progress")]
    public async Task AttachmentHoldOriginsAreImmutableAsync(string mutation)
    {
        using CandidateGateFixture fixture = new();
        CandidatePolicyBinding binding = await fixture.Gate.ResolveAsync(fixture.Sign(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        (JsonObject descriptor, JsonObject result) = Evidence(binding, fixture.Context);
        descriptor["bindings"]!["run"]!["role"] = "attached";
        descriptor["bindings"]!["run"]!["ownerRunId"] = "owner-run";
        descriptor["bindings"]!["run"]!["attachedRunId"] = binding.RunId;
        result["bindings"]!["run"] = descriptor["bindings"]!["run"]!.DeepClone();
        JsonNode hold = JsonSerializer.SerializeToNode(new { originalAttachmentRequestId = "hold-1", environmentId = "sample-environment", ownerRunId = "owner-run", attachedRunId = binding.RunId, requestedHoldSeconds = 60, acceptedAt = "2026-10-22T12:00:00Z", effectiveHoldSeconds = 60, expiresAt = "2026-10-22T12:01:00Z", end = new { state = "active" } })!;
        descriptor["bindings"]!["attachments"]!["holds"] = new JsonArray(hold.DeepClone());
        result["bindings"]!["attachments"]!["holds"] = new JsonArray(hold);
        if (mutation == "progress")
        {
            hold["end"] = JsonSerializer.SerializeToNode(new { state = "ended", endedAt = "2026-10-22T12:00:30Z", reason = "terminal-outcome" });
            JsonNode later = hold.DeepClone();
            later["originalAttachmentRequestId"] = "hold-2";
            later["attachedRunId"] = "attached-2";
            result["bindings"]!["attachments"]!["holds"]!.AsArray().Add(later);
            CandidatePolicyValidator.ValidateEvidence(binding, JsonSerializer.SerializeToElement(descriptor), JsonSerializer.SerializeToElement(result));
        }
        else
        {
            hold[mutation] = mutation == "requestedHoldSeconds" ? JsonValue.Create(120) : JsonValue.Create("2026-10-22T12:02:00Z");
            Should.Throw<CandidatePolicyException>(() => CandidatePolicyValidator.ValidateEvidence(binding, JsonSerializer.SerializeToElement(descriptor), JsonSerializer.SerializeToElement(result))).Condition.ShouldBe("descriptor-result-disagreement");
        }
    }

    /// <summary>Contradictory passing durations cannot exceed either independent budget.</summary>
    /// <param name="deadline">The deadline to overrun.</param>
    /// <returns>The named policy refusal and continued validity of a failed timeout representation.</returns>
    [Theory]
    [InlineData("startup")]
    [InlineData("execution")]
    public async Task PassingActualDurationsCannotExceedBudgetsAsync(string deadline)
    {
        using CandidateGateFixture fixture = new();
        CandidatePolicyBinding binding = await fixture.Gate.ResolveAsync(fixture.Sign(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        (JsonObject descriptor, JsonObject result) = Evidence(binding, fixture.Context);
        if (deadline == "execution")
        {
            JsonNode timing = JsonSerializer.SerializeToNode(new { state = "populated", origin = "test-execution-started", originAt = "2026-10-22T12:00:10Z", effectiveSeconds = 10, expiresAt = "2026-10-22T12:00:20Z", configurationContentIdentity = "sha256:" + new string('1', 64) })!;
            descriptor["bindings"]!["deadlines"]!["execution"] = timing.DeepClone();
            result["bindings"]!["deadlines"]!["execution"] = timing;
        }

        result["bindings"]!["deadlines"]![deadline]!["actualDurationSeconds"] = deadline == "startup" ? 601 : 11;
        Should.Throw<CandidatePolicyException>(() => CandidatePolicyValidator.ValidateEvidence(binding, JsonSerializer.SerializeToElement(descriptor), JsonSerializer.SerializeToElement(result))).Condition.ShouldBe("passing-deadline-exceeded");
        result["terminal"]!["outcome"] = "failed";
        result["terminal"]!["cause"] = deadline == "startup" ? "startup-timeout" : "execution-timeout";
        using PlatformManifestTestWorkspace workspace = new();
        string path = Path.Combine(workspace.Root, "timeout.json");
        await File.WriteAllTextAsync(path, result.ToJsonString(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        TestEnvironmentContractReader.ReadResult(path, TestContext.Current.CancellationToken).IsValid.ShouldBeTrue();
    }

    /// <summary>Malformed independently loaded enrollment always produces metadata-only HXP301 JSON.</summary>
    /// <param name="field">The missing/null enrollment field.</param>
    /// <returns>The public stable enrollment refusal.</returns>
    [Theory]
    [InlineData("all")]
    [InlineData("WorkflowRef")]
    [InlineData("WorkflowSha")]
    [InlineData("Environment")]
    [InlineData("CallerWorkflowPath")]
    [InlineData("CallerContentIdentity")]
    [InlineData("ConsumerJobId")]
    [InlineData("ConsumerJobName")]
    public async Task MalformedEnrollmentHasStablePublicJsonAsync(string field)
    {
        using CandidateGateFixture fixture = new();
        JsonObject config = field == "all" ? [] : JsonSerializer.SerializeToNode(fixture.Configuration)!.AsObject();
        if (field != "all")
        {
            config[field] = null;
        }

        CandidateGateClient gate = new(fixture.Client, JsonSerializer.Deserialize<CandidateGateConfiguration>(config.ToJsonString())!, "fixture-read-token");
        CompositionEngineOptions options = new("unused", "unused") { CandidateGateClientOverride = gate };
        StringWriter output = new();
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable lifetime = output.ConfigureAwait(true);
        int exit = await ModuleCommandApplication.InvokeAsync(["validate-result", "--candidate-request", "/private/unreadable-request", "--environment", "/private/environment", "--result", "/private/result", "--output", "json"], output, TextWriter.Null, TestContext.Current.CancellationToken, compositionOptions: options).ConfigureAwait(true);
        exit.ShouldBe((int)ToolExitCode.UsageOrManifest);
        output.ToString().ShouldContain("HXP301");
        output.ToString().ShouldContain("issuer-not-enrolled");
        output.ToString().ShouldNotContain("/private/");
    }

    /// <summary>Public candidate invocations preserve startup ownership of either kind, never adopt an unissued identity, and refuse stale, dirty or repeated inputs.</summary>
    /// <param name="mutation">The checkout violation.</param>
    /// <returns>The issued startup bindings or named refusal with preserved prior owners.</returns>
    [Theory]
    [InlineData("head")]
    [InlineData("tracked")]
    [InlineData("untracked")]
    [InlineData("replay")]
    [InlineData("startup")]
    [InlineData("startup-release")]
    [InlineData("session")]
    [InlineData("prior-state")]
    [InlineData("prior-diagnostics")]
    [InlineData("unissued")]
    public async Task PublicCandidateCommandRefusesReplayAndInvalidGitInputsAsync(string mutation)
    {
        using PlatformManifestTestWorkspace workspace = new();
        using PlatformManifestTestWorkspace storage = new();
        using System.Diagnostics.Process readyHost = new();
        (ModuleTestSelection selected, _) = LocalRunLifecycleFixture.Create(workspace, "package");
        string manifest = workspace.Save();
        bool startup = mutation is "startup" or "startup-release";
        bool acceptedStartup = startup || mutation is "session" or "prior-state" or "prior-diagnostics";

        // Explicit offline release fixtures exercise real engine ownership without claiming live qualification.
        CompositionDeclarationOptions? packageDeclarations = acceptedStartup ? DeclarationClosureTests.PackageOptions(workspace.Root) : null;
        _ = await GitAsync(workspace.Root, "init", "--quiet").ConfigureAwait(true);
        _ = await GitAsync(workspace.Root, "config", "user.name", "Fixture").ConfigureAwait(true);
        _ = await GitAsync(workspace.Root, "config", "user.email", "fixture@example.invalid").ConfigureAwait(true);
        _ = await GitAsync(workspace.Root, "add", ".").ConfigureAwait(true);
        _ = await GitAsync(workspace.Root, "commit", "--quiet", "-m", "test: create base").ConfigureAwait(true);
        string baseCommit = (await GitAsync(workspace.Root, "rev-parse", "HEAD").ConfigureAwait(true)).Output.Trim();
        _ = await GitAsync(workspace.Root, "checkout", "--quiet", "-b", "feature").ConfigureAwait(true);
        _ = await GitAsync(workspace.Root, "commit", "--quiet", "--allow-empty", "-m", "test: create head").ConfigureAwait(true);
        string head = (await GitAsync(workspace.Root, "rev-parse", "HEAD").ConfigureAwait(true)).Output.Trim();
        _ = await GitAsync(workspace.Root, "checkout", "--quiet", "-b", "candidate", baseCommit).ConfigureAwait(true);
        _ = await GitAsync(workspace.Root, "merge", "--quiet", "--no-ff", "feature", "-m", "test: merge candidate").ConfigureAwait(true);
        string merge = (await GitAsync(workspace.Root, "rev-parse", "HEAD").ConfigureAwait(true)).Output.Trim();
        using CandidateGateFixture fixture = new(module: selected.ModuleId);
        fixture.BindCandidate(merge, head, baseCommit);
        if (mutation == "startup-release")
        {
            UseReleaseDispatch(fixture);
        }

        string request = fixture.Sign();
        if (mutation == "head")
        {
            _ = await GitAsync(workspace.Root, "checkout", "--quiet", "feature").ConfigureAwait(true);
        }
        else if (mutation == "replay")
        {
            fixture.ConsumerProofMode = "issuance";
        }
        else if (mutation is "tracked" or "untracked")
        {
            await File.WriteAllTextAsync(Path.Combine(workspace.Root, mutation == "tracked" ? "README.md" : "uncommitted.cs"), "uncommitted candidate input", TestContext.Current.CancellationToken).ConfigureAwait(true);
        }

        CandidatePolicyBinding binding = await fixture.Gate.ResolveAsync(request, TestContext.Current.CancellationToken).ConfigureAwait(true);
        int starts = 0;
        Func<string, CancellationToken, Task<CompositionStartResult>>? startOverride = null;
        if (!acceptedStartup)
        {
            startOverride = (_, _) =>
            {
                starts++;
                throw new InvalidOperationException("An invalid checkout started services.");
            };
        }

        Func<string, ModuleTestSelection, CancellationToken, Task<CompositionStartResult>>? selectedStartOverride = null;
        if (mutation == "unissued")
        {
            // A start that reports no run cannot borrow the binding's identity or its prior committed outcome.
            selectedStartOverride = (_, _, _) => Task.FromResult(new CompositionStartResult(new ToolCommandResult("failed", ToolOutcome.Passed().Fail(ToolPhase.Prerequisite, ToolFailureCategory.PrerequisiteUnavailable, "HXR014", ToolExitCode.PrerequisiteUnavailable), []), null, null));
        }
        else if (mutation == "session")
        {
            selectedStartOverride = async (_, selection, token) =>
            {
                // A ready offline session exercises the command's issued-state handoff; its source
                // observations still refuse package qualification before any native child can start.
                CompositionRunPlan plan = await TestEnvironmentProvisioningFixture.PrepareAsync(CompositionTestFiles.CreatePlan(storage.Root) with { RunId = binding.RunId, AttemptId = binding.AttemptId, CandidatePolicy = binding, SelectedTest = selection, Workspace = Path.Combine(storage.Root, "runs", binding.RunId) }, manifest, storage.Root).ConfigureAwait(false);
                CompositionReadiness readiness = TestEnvironmentProvisioningFixture.Observe(new CompositionReadiness(CompositionReadiness.SupportedSchema, plan.RunId, new Uri("http://127.0.0.1:20012/"), null, [new("source-owned", "process", "Healthy")]), selection.ModuleId);
                token.ThrowIfCancellationRequested();
                return new CompositionStartResult(new("ready", ToolOutcome.Passed(), []), plan.RunId, new(plan, readiness, "offline-session-key", readyHost));
            };
        }

        CompositionEngineOptions options = new("unused-apphost", "unused-child")
        {
            CandidateGateClientOverride = fixture.Gate,
            SourceMapping = new Hexalith.Builds.Tooling.Workspace.SourceMapping(Hexalith.Builds.Tooling.Workspace.WorkspaceMode.Package, workspace.Root, "sample", [new("sample", "source", workspace.Root)], true),
            RootManifestCheckOverride = (_, _) => Task.FromResult(true),
            StateDirectory = Path.Combine(storage.Root, "state"),
            WorkspaceRoot = Path.Combine(storage.Root, "runs"),
            AspireCommand = Path.Combine(storage.Root, "missing-aspire"),
            DockerCommand = CompositionTestFiles.CreateStubDocker(storage.Root),
            RetainOnFailure = false,
            PlatformStartOverride = startOverride,
            SelectedPlatformStartOverride = selectedStartOverride,
            DeclarationOptionsOverride = declarations => declarations with
            {
                // This candidate-policy fixture supplies unpinned synthetic release declarations.
                ConsumerProjectName = null,
                ReleaseCommits = packageDeclarations?.ReleaseCommits ?? declarations.ReleaseCommits,
                ReleaseSnapshotHashes = packageDeclarations?.ReleaseSnapshotHashes ?? declarations.ReleaseSnapshotHashes,
            },
        };
        CompositionRunStateStore store = new(options.StateDirectory);
        string ownerWorkspace = Path.Combine(options.WorkspaceRoot, binding.RunId);
        string priorDiagnostics = Path.Combine(options.StateDirectory, "diagnostics", binding.RunId);
        byte[]? originalState = null;
        string priorRecord = Path.Combine(priorDiagnostics, "selected-test.json");
        byte[]? originalRecord = null;
        if (mutation == "unissued")
        {
            ModuleTestRunRecord passed = new(binding.RunId, binding.RunId, selected, null, null, null, null, null, false, [], "completed", ToolOutcome.Passed(), DateTimeOffset.UtcNow, "unknown", new([], []));
            _ = Directory.CreateDirectory(priorDiagnostics);
            await CompositionDocumentStore.WriteAsync(priorRecord, passed, TestContext.Current.CancellationToken).ConfigureAwait(true);
            originalRecord = await File.ReadAllBytesAsync(priorRecord, TestContext.Current.CancellationToken).ConfigureAwait(true);
        }
        else if (mutation is "prior-state" or "prior-diagnostics")
        {
            _ = Directory.CreateDirectory(ownerWorkspace);
            await File.WriteAllTextAsync(Path.Combine(ownerWorkspace, "peer.txt"), "owner survives", TestContext.Current.CancellationToken).ConfigureAwait(true);
            if (mutation == "prior-state")
            {
                await store.WriteAsync(CompositionRunPlanFactory.CreateInitialState(binding.RunId, ownerWorkspace, selected.ManifestHash, DateTimeOffset.UtcNow), TestContext.Current.CancellationToken).ConfigureAwait(true);
                originalState = await File.ReadAllBytesAsync(store.PathFor(binding.RunId), TestContext.Current.CancellationToken).ConfigureAwait(true);
            }
            else
            {
                _ = Directory.CreateDirectory(priorDiagnostics);
                await File.WriteAllTextAsync(Path.Combine(priorDiagnostics, "first-result.txt"), "first result survives", TestContext.Current.CancellationToken).ConfigureAwait(true);
            }
        }

        string[] variables = ["CI", "GITHUB_ACTIONS", "GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_JOB", "RUNNER_OS", "RUNNER_ENVIRONMENT"];
        string?[] previous = [.. variables.Select(Environment.GetEnvironmentVariable)];
        string[] values = ["true", "true", "Hexalith/Orders", "101", "1", "integration", "Linux", "github-hosted"];
        try
        {
            for (int index = 0; index < variables.Length; index++)
            {
                Environment.SetEnvironmentVariable(variables[index], values[index]);
            }

            StringWriter output = new();
            await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable lifetime = output.ConfigureAwait(true);
            int exit = await ModuleCommandApplication.InvokeAsync(["test", "--manifest", manifest, "--profile", "verify", "--mode", "package", "--candidate-request", request, "--output", "json"], output, TextWriter.Null, TestContext.Current.CancellationToken, typeof(ModuleCommandApplication).Assembly.Location, options).ConfigureAwait(true);
            starts.ShouldBe(0);
            if (mutation == "unissued")
            {
                exit.ShouldBe((int)ToolExitCode.PrerequisiteUnavailable, output.ToString());
                output.ToString().ShouldContain("HXR014");
                output.ToString().ShouldNotContain(binding.RunId);
                (await File.ReadAllBytesAsync(priorRecord, TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldBe(originalRecord);
                _ = Directory.GetFileSystemEntries(priorDiagnostics).ShouldHaveSingleItem();
                return;
            }

            if (startup || mutation == "session")
            {
                exit.ShouldBe((int)(startup ? ToolExitCode.PrerequisiteUnavailable : ToolExitCode.ProductOrTest), output.ToString());
                string path = Path.Combine(priorDiagnostics, "test-result.json");
                TestEnvironmentContractReadResult observed = TestEnvironmentContractReader.ReadResult(path, TestContext.Current.CancellationToken);
                observed.IsValid.ShouldBeTrue(output.ToString());
                JsonElement bindings = observed.Document!.Value.GetProperty("bindings");
                bindings.GetProperty("run").GetProperty("runId").GetString().ShouldBe(binding.RunId);
                bindings.GetProperty("run").GetProperty("attemptId").GetString().ShouldBe(binding.AttemptId);
                foreach (string field in new[] { "candidate", "decision", "reuseLineage" })
                {
                    JsonElement expected = field switch { "candidate" => binding.Candidate, "decision" => binding.Decision, _ => binding.ReuseLineage };
                    JsonNode.DeepEquals(JsonNode.Parse(bindings.GetProperty(field).GetRawText()), JsonNode.Parse(expected.GetRawText())).ShouldBeTrue();
                }

                bindings.GetProperty("decision").GetProperty("kind").GetString().ShouldBe(mutation == "startup-release" ? "release" : "pr-merge");
                bindings.GetProperty("candidate").GetProperty("committedRevision").GetString().ShouldBe(merge);
                observed.Document.Value.GetProperty("terminal").GetProperty("outcome").GetString().ShouldBe("failed");
                if (mutation == "session")
                {
                    output.ToString().ShouldContain("HXT009");
                    return;
                }

                observed.Document.Value.GetProperty("terminal").GetProperty("cause").GetString().ShouldBe("startup-failure");

                // Cleanup may delete active state; preserved diagnostics still make a second invocation a reuse.
                _ = store.Delete(binding.RunId);
                StringWriter repeated = new();
                await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable repeatedLifetime = repeated.ConfigureAwait(true);
                int retry = await ModuleCommandApplication.InvokeAsync(["test", "--manifest", manifest, "--profile", "verify", "--mode", "package", "--candidate-request", request, "--output", "json"], repeated, TextWriter.Null, TestContext.Current.CancellationToken, typeof(ModuleCommandApplication).Assembly.Location, options).ConfigureAwait(true);
                retry.ShouldBe((int)ToolExitCode.UsageOrManifest, repeated.ToString());
                repeated.ToString().ShouldContain("fresh-producing-run-required");
                TestEnvironmentContractReader.ReadResult(path, TestContext.Current.CancellationToken).Document!.Value.GetProperty("terminal").GetProperty("cause").GetString().ShouldBe("startup-failure");
            }
            else
            {
                exit.ShouldBe((int)ToolExitCode.UsageOrManifest, output.ToString());
                output.ToString().ShouldContain("HXP301");
                string condition = mutation switch { "replay" => "issuer-authentication-required", "prior-state" or "prior-diagnostics" => "fresh-producing-run-required", _ => "clean-exact-candidate-checkout-required" };
                output.ToString().ShouldContain(condition);
                if (acceptedStartup)
                {
                    (await File.ReadAllTextAsync(Path.Combine(ownerWorkspace, "peer.txt"), TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldBe("owner survives");
                    if (originalState is not null)
                    {
                        (await File.ReadAllBytesAsync(store.PathFor(binding.RunId), TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldBe(originalState);
                        Directory.Exists(priorDiagnostics).ShouldBeFalse();
                    }
                    else
                    {
                        (await File.ReadAllTextAsync(Path.Combine(priorDiagnostics, "first-result.txt"), TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldBe("first result survives");
                        Directory.GetFileSystemEntries(priorDiagnostics).Length.ShouldBe(1);
                    }
                }
                else
                {
                    Directory.Exists(options.StateDirectory).ShouldBeFalse();
                    Directory.Exists(options.WorkspaceRoot).ShouldBeFalse();
                }
            }
        }
        finally
        {
            for (int index = 0; index < variables.Length; index++)
            {
                Environment.SetEnvironmentVariable(variables[index], previous[index]);
            }
        }
    }

    /// <summary>An actual missing Aspire executable records the issued candidate's first startup outcome and preserves peers.</summary>
    /// <returns>The durable partial-startup result and peer preservation assertions.</returns>
    [Fact]
    public async Task IssuedCandidatePrerequisiteFailurePublishesTerminalResultAsync()
    {
        using PlatformManifestTestWorkspace workspace = new();
        (ModuleTestSelection selected, _) = LocalRunLifecycleFixture.Create(workspace);
        string manifest = workspace.Save();
        using CandidateGateFixture fixture = new(module: selected.ModuleId);
        CandidatePolicyBinding binding = await fixture.Gate.ResolveAsync(fixture.Sign(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        CompositionRunPlan plan = await TestEnvironmentProvisioningFixture.PrepareAsync(CompositionTestFiles.CreatePlan(workspace.Root) with { SelectedTest = selected }, manifest, workspace.Root).ConfigureAwait(true);
        CompositionEngineOptions options = LocalRunLifecycleFixture.Options(workspace.Root, selected) with
        {
            CandidatePolicy = binding,
            SourceMapping = plan.SourceMapping,
            AspireCommand = Path.Combine(workspace.Root, "missing-aspire"),
            RetainOnFailure = false,
        };
        CompositionEngine engine = new(options);
        string peer = Guid.NewGuid().ToString("N");
        string peerWorkspace = Path.Combine(options.WorkspaceRoot, peer);
        _ = Directory.CreateDirectory(peerWorkspace);
        string sentinel = Path.Combine(peerWorkspace, "peer.txt");
        await File.WriteAllTextAsync(sentinel, "peer survives", TestContext.Current.CancellationToken).ConfigureAwait(true);
        await engine.StateStore.WriteAsync(CompositionRunPlanFactory.CreateInitialState(peer, peerWorkspace, selected.ManifestHash, DateTimeOffset.UtcNow), TestContext.Current.CancellationToken).ConfigureAwait(true);
        CompositionStartResult started = await engine.StartAsync(manifest, TestContext.Current.CancellationToken).ConfigureAwait(true);
        started.Result.Outcome.ExitCode.ShouldBe(ToolExitCode.PrerequisiteUnavailable);
        string resultPath = Path.Combine(options.StateDirectory, "diagnostics", binding.RunId, "test-result.json");
        TestEnvironmentContractReadResult result = TestEnvironmentContractReader.ReadResult(resultPath, TestContext.Current.CancellationToken);
        result.IsValid.ShouldBeTrue(string.Join(';', result.Diagnostics.Select(item => item.Message)));
        result.Document!.Value.GetProperty("terminal").GetProperty("outcome").GetString().ShouldBe("failed");
        result.Document.Value.GetProperty("terminal").GetProperty("cause").GetString().ShouldBe("startup-failure");
        result.Document.Value.GetProperty("bindings").GetProperty("run").GetProperty("attemptId").GetString().ShouldBe(binding.AttemptId);
        result.Document.Value.GetProperty("bindings").GetProperty("candidate").GetProperty("committedRevision").GetString().ShouldBe(CandidateGateFixture.Merge);
        (await File.ReadAllTextAsync(sentinel, TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldBe("peer survives");
        _ = (await engine.StateStore.TryReadAsync(peer, TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldNotBeNull();
    }

    /// <summary>The public validator names exact-policy and no-reuse violations before schema refusals.</summary>
    /// <param name="mutation">The raw policy violation.</param>
    /// <param name="documentKind">The document carrying the violation.</param>
    /// <returns>The stable HXP301 policy condition.</returns>
    [Theory]
    [InlineData("expected", "descriptor")]
    [InlineData("loaded", "result")]
    [InlineData("reuseAllowed", "result")]
    [InlineData("sourceRunIds", "result")]
    [InlineData("sourceDecisionIds", "descriptor")]
    [InlineData("policyId", "result")]
    [InlineData("policyId", "descriptor")]
    public async Task PublicValidatorNamesRawPolicyViolationsAsync(string mutation, string documentKind)
    {
        using CandidateGateFixture fixture = new();
        string request = fixture.Sign();
        CandidatePolicyBinding binding = await fixture.Gate.ResolveAsync(request, TestContext.Current.CancellationToken).ConfigureAwait(true);
        (JsonObject descriptor, JsonObject result) = Evidence(binding, fixture.Context);
        JsonObject target = documentKind == "result" ? result : descriptor;
        if (mutation is "expected" or "loaded")
        {
            _ = target["bindings"]!["artifacts"]![mutation]!["items"]![0]!.AsObject().Remove("contentIdentity");
        }
        else if (mutation == "policyId")
        {
            target["policyId"] = "foreign-policy";
        }
        else
        {
            target["bindings"]!["reuseLineage"]![mutation] = mutation == "reuseAllowed" ? JsonValue.Create(true) : new JsonArray("unchanged-module-evidence");
        }

        using PlatformManifestTestWorkspace workspace = new();
        string descriptorPath = Path.Combine(workspace.Root, "environment.json");
        string resultPath = Path.Combine(workspace.Root, "result.json");
        await File.WriteAllTextAsync(descriptorPath, descriptor.ToJsonString(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        await File.WriteAllTextAsync(resultPath, result.ToJsonString(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        StringWriter output = new();
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable lifetime = output.ConfigureAwait(true);
        int exit = await ModuleCommandApplication.InvokeAsync(["validate-result", "--candidate-request", request, "--environment", descriptorPath, "--result", resultPath, "--output", "json"], output, TextWriter.Null, TestContext.Current.CancellationToken, compositionOptions: new("unused", "unused") { CandidateGateClientOverride = fixture.Gate }).ConfigureAwait(true);
        exit.ShouldBe((int)ToolExitCode.UsageOrManifest);
        output.ToString().ShouldContain("HXP301");
        output.ToString().ShouldContain(mutation switch
        {
            "policyId" => "exact-policy-required",
            "expected" or "loaded" => "Orders",
            _ => "no-cross-decision-reuse",
        });
    }

    /// <summary>A passing observation must measure every populated independent deadline.</summary>
    /// <param name="deadline">The populated deadline lacking its measurement.</param>
    /// <returns>The missing measurement refusal.</returns>
    [Theory]
    [InlineData("startup")]
    [InlineData("execution")]
    public async Task PassingPopulatedDeadlinesRequireActualDurationAsync(string deadline)
    {
        using CandidateGateFixture fixture = new();
        CandidatePolicyBinding binding = await fixture.Gate.ResolveAsync(fixture.Sign(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        (JsonObject descriptor, JsonObject result) = Evidence(binding, fixture.Context);
        if (deadline == "execution")
        {
            JsonNode timing = JsonSerializer.SerializeToNode(new { state = "populated", origin = "test-execution-started", originAt = "2026-10-22T12:00:10Z", effectiveSeconds = 10, expiresAt = "2026-10-22T12:00:20Z", configurationContentIdentity = "sha256:" + new string('1', 64) })!;
            descriptor["bindings"]!["deadlines"]![deadline] = timing.DeepClone();
            result["bindings"]!["deadlines"]![deadline] = timing;
        }

        _ = result["bindings"]!["deadlines"]![deadline]!.AsObject().Remove("actualDurationSeconds");
        Should.Throw<CandidatePolicyException>(() => CandidatePolicyValidator.ValidateEvidence(binding, JsonSerializer.SerializeToElement(descriptor), JsonSerializer.SerializeToElement(result))).Condition.ShouldBe("passing-duration-required");
    }

    /// <summary>Startup declarations cannot appear or disappear between descriptor and result.</summary>
    /// <param name="missingSide">The snapshot lacking its startup declarations.</param>
    /// <returns>The immutable declaration refusal.</returns>
    [Theory]
    [InlineData("descriptor")]
    [InlineData("result")]
    public async Task StartupDeclarationPopulationIsImmutableAsync(string missingSide)
    {
        using CandidateGateFixture fixture = new();
        CandidatePolicyBinding binding = await fixture.Gate.ResolveAsync(fixture.Sign(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        (JsonObject descriptor, JsonObject result) = Evidence(binding, fixture.Context);
        (missingSide == "descriptor" ? descriptor : result)["bindings"]!["environment"]!["startupTasks"] = JsonSerializer.SerializeToNode(new { state = "not-yet-populated" });
        Should.Throw<CandidatePolicyException>(() => CandidatePolicyValidator.ValidateEvidence(binding, JsonSerializer.SerializeToElement(descriptor), JsonSerializer.SerializeToElement(result))).Condition.ShouldBe("descriptor-result-disagreement");
    }

    /// <summary>Only canonical independently enrolled identities can ever match GitHub observations.</summary>
    /// <param name="field">The noncanonical enrollment value.</param>
    /// <param name="prefixed">Whether a content identity keeps its <c>sha256:</c> prefix but uses uppercase hex.</param>
    /// <returns>The enrollment refusal.</returns>
    [Theory]
    [InlineData("WorkflowSha", false)]
    [InlineData("CallerContentIdentity", false)]
    [InlineData("CallerContentIdentity", true)]
    public async Task EnrollmentRejectsUnmatchableIdentityFormatsAsync(string field, bool prefixed)
    {
        using CandidateGateFixture fixture = new();
        JsonObject config = JsonSerializer.SerializeToNode(fixture.Configuration)!.AsObject();
        string contentIdentity = prefixed ? "sha256:" + new string('A', 64) : new string('a', 64);
        config[field] = field == "WorkflowSha" ? new string('F', 40) : contentIdentity;
        CandidateGateClient gate = new(fixture.Client, JsonSerializer.Deserialize<CandidateGateConfiguration>(config.ToJsonString())!, "fixture-read-token");
        CandidatePolicyException refusal = await Should.ThrowAsync<CandidatePolicyException>(() => gate.ResolveAsync(fixture.Sign(), TestContext.Current.CancellationToken)).ConfigureAwait(true);
        refusal.Condition.ShouldBe("issuer-not-enrolled");
    }

    /// <summary>A descriptor with no candidate issuance remains an explicit baseline diagnostic.</summary>
    /// <returns>The writer's baseline-only classification.</returns>
    [Fact]
    public async Task DescriptorWithoutCandidateRequestIsBaselineOnlyAsync()
    {
        using PlatformManifestTestWorkspace workspace = new();
        (ModuleTestSelection selected, _) = LocalRunLifecycleFixture.Create(workspace);
        CompositionRunPlan plan = await TestEnvironmentProvisioningFixture.PrepareAsync(CompositionTestFiles.CreatePlan(workspace.Root) with { SelectedTest = selected }, workspace.Save(), workspace.Root).ConfigureAwait(true);
        plan = plan with { ExecutionTiming = ModuleTestExecutionTiming.Start(selected, DateTimeOffset.UtcNow) };
        CompositionReadiness ready = TestEnvironmentProvisioningFixture.Observe(new CompositionReadiness(CompositionReadiness.SupportedSchema, plan.RunId, new Uri("http://127.0.0.1:20012/"), null, [new("eventstore", "project", "Healthy")]), selected.ModuleId);
        using System.Diagnostics.Process host = new();
        string path = await TestEnvironmentDescriptorWriter.WriteAsync(new(plan, ready, "fixture-key", host), TestContext.Current.CancellationToken).ConfigureAwait(true);
        TestEnvironmentContractReader.ReadDescriptor(path, TestContext.Current.CancellationToken).Document!.Value.GetProperty("bindings").GetProperty("candidate").GetProperty("classification").GetString().ShouldBe("baseline-only");
    }

    /// <summary>Pre-issuance cancellation cannot invent a producing run or attach candidate bindings to a random identity.</summary>
    /// <param name="startupTimeout">Whether cancellation belongs to the startup clock rather than the owner.</param>
    /// <returns>The unowned timeout or cancellation and untouched producing identity.</returns>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task CancellationWhileCandidateInitializationWaitsRemainsUnownedAsync(bool startupTimeout)
    {
        using PlatformManifestTestWorkspace workspace = new();
        using CandidateGateFixture fixture = new(module: "sample");
        (string manifest, CandidatePolicyBinding binding, CompositionEngineOptions options) = await PrepareCandidateEngineAsync(workspace, fixture).ConfigureAwait(true);
        options = options with { SelectedExecutionOwnerToken = startupTimeout ? CancellationToken.None : null };
        CompositionEngine engine = new(options);
        _ = Directory.CreateDirectory(options.StateDirectory);
        FileStream held = new(CandidateIssuanceLock(options, binding), FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.None);
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable heldLifetime = held.ConfigureAwait(true);
        using CancellationTokenSource invocation = new();
        Task<CompositionStartResult> pending = engine.StartAsync(manifest, invocation.Token);
        pending.IsCompleted.ShouldBeFalse();
        await invocation.CancelAsync().ConfigureAwait(true);
        CompositionStartResult result = await pending.WaitAsync(TimeSpan.FromSeconds(10), TestContext.Current.CancellationToken).ConfigureAwait(true);
        result.RunId.ShouldBeNull();
        result.Result.Outcome.ExitCode.ShouldBe(startupTimeout ? ToolExitCode.TopologyOrLifecycle : ToolExitCode.Cancelled);
        engine.CandidateStateIssued.ShouldBeFalse();
        Path.Exists(engine.StateStore.PathFor(binding.RunId)).ShouldBeFalse();
        Directory.Exists(Path.Combine(options.StateDirectory, "diagnostics", binding.RunId)).ShouldBeFalse();
        Directory.Exists(options.WorkspaceRoot).ShouldBeFalse();
        Directory.GetFiles(options.StateDirectory, "test-result.json", SearchOption.AllDirectories).ShouldBeEmpty();
        if (startupTimeout)
        {
            string report = Directory.GetFiles(Path.Combine(options.StateDirectory, "diagnostics", "before-run"), "summary.json", SearchOption.AllDirectories).ShouldHaveSingleItem();
            using JsonDocument summary = JsonDocument.Parse(await File.ReadAllTextAsync(report, TestContext.Current.CancellationToken).ConfigureAwait(true));
            summary.RootElement.GetProperty("runId").ValueKind.ShouldBe(JsonValueKind.Null);
        }
    }

    /// <summary>A malformed existing state entry is reserved and remains byte-for-byte intact without diagnostic mutation.</summary>
    /// <returns>The fresh-run refusal and preserved malformed owner bytes.</returns>
    [Fact]
    public async Task MalformedExistingCandidateStateRefusesBeforeTouchingDiagnosticsAsync()
    {
        using PlatformManifestTestWorkspace workspace = new();
        using CandidateGateFixture fixture = new(module: "sample");
        (string manifest, CandidatePolicyBinding binding, CompositionEngineOptions options) = await PrepareCandidateEngineAsync(workspace, fixture).ConfigureAwait(true);
        CompositionEngine engine = new(options);
        _ = Directory.CreateDirectory(options.StateDirectory);
        string statePath = engine.StateStore.PathFor(binding.RunId);
        byte[] malformed = "{malformed owner bytes"u8.ToArray();
        await File.WriteAllBytesAsync(statePath, malformed, TestContext.Current.CancellationToken).ConfigureAwait(true);
        CandidatePolicyException refusal = await Should.ThrowAsync<CandidatePolicyException>(() => engine.StartAsync(manifest, TestContext.Current.CancellationToken)).ConfigureAwait(true);
        refusal.Condition.ShouldBe("fresh-producing-run-required");
        (await File.ReadAllBytesAsync(statePath, TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldBe(malformed);
        Directory.Exists(Path.Combine(options.StateDirectory, "diagnostics")).ShouldBeFalse();
        Directory.Exists(options.WorkspaceRoot).ShouldBeFalse();
        engine.CandidateStateIssued.ShouldBeFalse();
    }

    /// <summary>Two simultaneous candidate invocations cannot both issue the same producing identity.</summary>
    /// <returns>Exactly one issued owner, one stable refusal, and an unchanged durable producer binding.</returns>
    [Fact]
    public async Task ConcurrentCandidateStartsIssueExactlyOneOwnerAsync()
    {
        using PlatformManifestTestWorkspace workspace = new();
        using CandidateGateFixture fixture = new(module: "sample");
        (string manifest, CandidatePolicyBinding binding, CompositionEngineOptions options) = await PrepareCandidateEngineAsync(workspace, fixture).ConfigureAwait(true);
        CompositionEngine first = new(options);
        CompositionEngine second = new(options);
        _ = Directory.CreateDirectory(options.StateDirectory);
        FileStream held = new(CandidateIssuanceLock(options, binding), FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.None);
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable heldLifetime = held.ConfigureAwait(true);
        Task<CandidatePolicyException?> AttemptAsync(CompositionEngine engine) => ObserveCandidateStartAsync(engine, manifest);
        Task<CandidatePolicyException?> one = AttemptAsync(first);
        Task<CandidatePolicyException?> two = AttemptAsync(second);
        one.IsCompleted.ShouldBeFalse();
        two.IsCompleted.ShouldBeFalse();
        await held.DisposeAsync().ConfigureAwait(true);
        CandidatePolicyException?[] results = await Task.WhenAll(one, two).WaitAsync(TimeSpan.FromSeconds(15), TestContext.Current.CancellationToken).ConfigureAwait(true);
        results.Count(result => result is null).ShouldBe(1);
        results.OfType<CandidatePolicyException>().ShouldHaveSingleItem().Condition.ShouldBe("fresh-producing-run-required");
        new[] { first, second }.Count(engine => engine.CandidateStateIssued).ShouldBe(1);
        CompositionEngine alternate = new(options with { StateDirectory = Path.Combine(workspace.Root, "alternate-state") });
        (await AttemptAsync(alternate).ConfigureAwait(true)).ShouldNotBeNull().Condition.ShouldBe("fresh-producing-run-required");
        JsonElement result = TestEnvironmentContractReader.ReadResult(Path.Combine(options.StateDirectory, "diagnostics", binding.RunId, "test-result.json"), TestContext.Current.CancellationToken).Document!.Value;
        result.GetProperty("bindings").GetProperty("run").GetProperty("runId").GetString().ShouldBe(binding.RunId);
        result.GetProperty("bindings").GetProperty("decision").GetProperty("producingAttemptId").GetString().ShouldBe(binding.AttemptId);
    }

    /// <summary>A waiting duplicate cannot reclaim a durable owner after active state cleanup.</summary>
    /// <returns>The refusal with unchanged archived owner, result and workspace bytes.</returns>
    [Fact]
    public async Task WaitingDuplicatePreservesOwnerWhenActiveStateIsRemovedAsync()
    {
        using PlatformManifestTestWorkspace workspace = new();
        using CandidateGateFixture fixture = new(module: "sample");
        (string manifest, CandidatePolicyBinding binding, CompositionEngineOptions options) = await PrepareCandidateEngineAsync(workspace, fixture).ConfigureAwait(true);
        CompositionEngine owner = new(options);
        _ = await owner.StartAsync(manifest, TestContext.Current.CancellationToken).ConfigureAwait(true);
        string directory = Path.Combine(options.StateDirectory, "diagnostics", binding.RunId);
        string archivePath = Path.Combine(directory, "owner.json");
        string resultPath = Path.Combine(directory, "test-result.json");
        byte[] archived = await File.ReadAllBytesAsync(archivePath, TestContext.Current.CancellationToken).ConfigureAwait(true);
        byte[] terminal = await File.ReadAllBytesAsync(resultPath, TestContext.Current.CancellationToken).ConfigureAwait(true);
        string ownedWorkspace = Path.Combine(options.WorkspaceRoot, binding.RunId);
        _ = Directory.CreateDirectory(ownedWorkspace);
        string sentinel = Path.Combine(ownedWorkspace, "owner.txt");
        await File.WriteAllTextAsync(sentinel, "owner survives", TestContext.Current.CancellationToken).ConfigureAwait(true);
        FileStream held = new(CandidateIssuanceLock(options, binding), FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.None);
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable heldLifetime = held.ConfigureAwait(true);
        CompositionEngine duplicate = new(options);
        Task<CompositionStartResult> pending = duplicate.StartAsync(manifest, TestContext.Current.CancellationToken);
        pending.IsCompleted.ShouldBeFalse();
        owner.StateStore.Delete(binding.RunId).ShouldBeTrue();
        await held.DisposeAsync().ConfigureAwait(true);
        CandidatePolicyException refusal = await Should.ThrowAsync<CandidatePolicyException>(() => pending.WaitAsync(TimeSpan.FromSeconds(10), TestContext.Current.CancellationToken)).ConfigureAwait(true);
        refusal.Condition.ShouldBe("fresh-producing-run-required");
        duplicate.CandidateStateIssued.ShouldBeFalse();
        (await File.ReadAllBytesAsync(archivePath, TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldBe(archived);
        (await File.ReadAllBytesAsync(resultPath, TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldBe(terminal);
        (await File.ReadAllTextAsync(sentinel, TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldBe("owner survives");
    }

    /// <summary>Matching unavailable startup or execution timing cannot qualify a passed result.</summary>
    /// <param name="deadline">The deadline left unpopulated in both documents.</param>
    /// <returns>The missing timing refusal while complete fixtures still require independent qualification.</returns>
    [Theory]
    [InlineData("startup")]
    [InlineData("execution")]
    public async Task PassingResultRefusesMatchingUnavailableTimingAsync(string deadline)
    {
        using CandidateGateFixture fixture = new();
        CandidatePolicyBinding binding = await fixture.Gate.ResolveAsync(fixture.Sign(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        (JsonObject descriptor, JsonObject result) = Evidence(binding, fixture.Context);
        descriptor["bindings"]!["deadlines"]![deadline] = JsonSerializer.SerializeToNode(new { state = "not-yet-populated" });
        result["bindings"]!["deadlines"]![deadline] = descriptor["bindings"]!["deadlines"]![deadline]!.DeepClone();
        Should.Throw<CandidatePolicyException>(() => CandidatePolicyValidator.ValidateEvidence(binding, JsonSerializer.SerializeToElement(descriptor), JsonSerializer.SerializeToElement(result))).Condition.ShouldBe("passing-duration-required");
    }

    private static string CandidateIssuanceLock(CompositionEngineOptions options, CandidatePolicyBinding binding) => Path.Combine(options.StateDirectory, "candidate-issuance-" + binding.RunId + ".lock");

    private static void UseReleaseDispatch(CandidateGateFixture fixture)
    {
        // A release dispatch carries no PR binding; its decision targets the dispatched main revision.
        fixture.Payload["kind"] = "release";
        _ = fixture.Payload.Remove("pr");
        _ = fixture.Payload.Remove("epoch");
    }

    private static async Task<CandidatePolicyException?> ObserveCandidateStartAsync(CompositionEngine engine, string manifest)
    {
        try
        {
            _ = await engine.StartAsync(manifest, TestContext.Current.CancellationToken).ConfigureAwait(false);
            return null;
        }
        catch (CandidatePolicyException refusal)
        {
            return refusal;
        }
    }

    private static async Task<(string Manifest, CandidatePolicyBinding Binding, CompositionEngineOptions Options)> PrepareCandidateEngineAsync(PlatformManifestTestWorkspace workspace, CandidateGateFixture fixture)
    {
        (ModuleTestSelection selected, _) = LocalRunLifecycleFixture.Create(workspace);
        string manifest = workspace.Save();
        selected.ModuleId.ShouldBe(fixture.Configuration.ModuleId);
        CandidatePolicyBinding binding = await fixture.Gate.ResolveAsync(fixture.Sign(), TestContext.Current.CancellationToken).ConfigureAwait(false);
        CompositionRunPlan plan = await TestEnvironmentProvisioningFixture.PrepareAsync(CompositionTestFiles.CreatePlan(workspace.Root) with { SelectedTest = selected }, manifest, workspace.Root).ConfigureAwait(false);
        CompositionEngineOptions options = LocalRunLifecycleFixture.Options(workspace.Root, selected) with
        {
            CandidatePolicy = binding,
            SourceMapping = plan.SourceMapping,
            AspireCommand = Path.Combine(workspace.Root, "missing-aspire"),
        };
        return (manifest, binding, options);
    }

    private static async Task<CompositionProcessResult> GitAsync(string root, params string[] arguments)
    {
        CompositionProcessResult result = await Hexalith.Builds.ModuleTool.Tests.Workspace.WorkspaceGitFixture.RunGitAsync(root, arguments).ConfigureAwait(true);
        result.ExitCode.ShouldBe(0, result.ErrorOutput);
        return result;
    }

    private static (JsonObject Descriptor, JsonObject Result) Evidence(CandidatePolicyBinding binding, JsonElement context)
    {
        JsonObject descriptor = JsonNode.Parse(File.ReadAllText(Path.Combine(PlatformManifestTestWorkspace.RepositoryRoot, "test/fixtures/module/test-environment-v1/descriptor.json")))!.AsObject();
        JsonObject result = JsonNode.Parse(File.ReadAllText(Path.Combine(PlatformManifestTestWorkspace.RepositoryRoot, "test/fixtures/module/test-environment-v1/result.json")))!.AsObject();
        string content = "sha256:" + new string('1', 64);
        JsonObject bindings = descriptor["bindings"]!.AsObject();
        bindings["run"] = JsonSerializer.SerializeToNode(new { runId = binding.RunId, attemptId = binding.AttemptId, attemptSequence = binding.AttemptSequence, ownerRunId = binding.RunId, environmentId = "sample-environment", role = "owner" });
        bindings["candidate"] = JsonNode.Parse(binding.Candidate.GetRawText());
        bindings["decision"] = JsonNode.Parse(binding.Decision.GetRawText());
        bindings["reuseLineage"] = JsonNode.Parse(binding.ReuseLineage.GetRawText());
        bindings["environment"]!["mode"] = "package";
        bindings["environment"]!["executionContext"] = JsonNode.Parse(context.GetRawText());
        object qualification = new { state = "populated", referenceId = "offline-fixture-not-authentic", toolVersion = "1.0.0", toolContentIdentity = content, policyId = TestEnvironmentContractReader.PolicyId };
        bindings["tool"] = JsonSerializer.SerializeToNode(new { state = "populated", name = "hexalith-module", version = "1.0.0", contentIdentity = content, buildsAdoption = qualification, platformAcceptance = qualification, integrationQualification = qualification });
        bindings["artifacts"]!["expected"] = JsonSerializer.SerializeToNode(new { state = "populated", items = new[] { new { artifactId = "Orders", moduleId = "orders", kind = "contracts", version = "1.0.0", repository = "Hexalith/Orders", committedRevision = CandidateGateFixture.Merge, configuration = "Release", contentIdentity = content } } });
        bindings["artifacts"]!["loaded"] = JsonSerializer.SerializeToNode(new { state = "populated", items = _consumers.Select(consumer => new { artifactId = "Orders", moduleId = "orders", consumerKind = consumer, consumerId = consumer, contentIdentity = content }) });
        bindings["suite"]!["declared"] = JsonSerializer.SerializeToNode(new { state = "populated", suiteId = "required", suiteContentIdentity = content, configurationContentIdentity = content, requiredTestSetContentIdentity = content, requiredTestIds = _required });
        bindings["suite"]!["completion"] = JsonSerializer.SerializeToNode(new { state = "populated", executedSuiteContentIdentity = content, executedConfigurationContentIdentity = content, requiredTestSetContentIdentity = content, counts = new { required = 1, executed = 1, completed = 1, passed = 1, failed = 0, skipped = 0 }, tests = new[] { new { testId = "test-1", outcome = "passed" } } });
        result["bindings"] = bindings.DeepClone();
        return (descriptor, result);
    }
}