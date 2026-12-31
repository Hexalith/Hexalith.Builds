// <copyright file="CandidateRunnerTests.Qualification.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.ModuleTool.Tests;

using System.Text.Json;
using System.Text.Json.Nodes;

using Hexalith.Builds.ModuleTool.Cli;
using Hexalith.Builds.Tooling.CandidatePolicy;
using Hexalith.Builds.Tooling.Diagnostics;
using Hexalith.Builds.Tooling.TestEnvironment;

using Shouldly;

using Xunit;

public sealed partial class CandidateRunnerTests
{
    /// <summary>The public command must reauthenticate all three roles before the remaining checks.</summary>
    /// <param name="mutation">One changed input after original capture.</param>
    /// <returns>The public HXP301 condition.</returns>
    [Theory]
    [InlineData("original")]
    [InlineData("review-missing")]
    [InlineData("review-revision")]
    [InlineData("review-acceptance")]
    [InlineData("review-extra")]
    [InlineData("review-entry")]
    [InlineData("review-reader")]
    [InlineData("review-runtime")]
    [InlineData("review-deps")]
    [InlineData("host-source")]
    [InlineData("capture")]
    [InlineData("absent-suite")]
    [InlineData("wrong-key")]
    [InlineData("replay")]
    [InlineData("report-change")]
    [InlineData("member")]
    [InlineData("extra-member")]
    [InlineData("both-dll")]
    [InlineData("both-suite")]
    [InlineData("duplicate-id")]
    [InlineData("malformed-id")]
    [InlineData("missing-id")]
    [InlineData("no-task")]
    [InlineData("no-timeout")]
    [InlineData("skipped-id")]
    [InlineData("failed-id")]
    [InlineData("extra-id")]
    [InlineData("replaced-id")]
    [InlineData("empty-id")]
    [InlineData("hide-gateway")]
    [InlineData("role")]
    [InlineData("frozen-client")]
    [InlineData("archive-pin")]
    [InlineData("entry-pin")]
    [InlineData("image-pin")]
    [InlineData("no-client")]
    [InlineData("no-reader")]
    [InlineData("no-services")]
    [InlineData("no-tests")]
    [InlineData("no-loads")]
    [InlineData("no-artifacts")]
    [InlineData("wrong-selector")]
    [InlineData("changed-config")]
    [InlineData("stale-config")]
    [InlineData("missing-source")]
    [InlineData("substitute-test")]
    [InlineData("baseline")]
    [InlineData("prior-load")]
    [InlineData("duplicate-entry")]
    [InlineData("wrong-pin")]
    [InlineData("suite")]
    [InlineData("producer")]
    [InlineData("inventory")]
    [InlineData("foreign-aggregate")]
    [InlineData("aggregate")]
    [InlineData("origin")]
    [InlineData("workflow")]
    [InlineData("workflow-bytes")]
    [InlineData("attempt")]
    [InlineData("failed")]
    [InlineData("revision")]
    [InlineData("artifact")]
    [InlineData("archive")]
    [InlineData("signer")]
    [InlineData("scope")]
    [InlineData("release")]
    [InlineData("revoked")]
    [InlineData("superseded")]
    [InlineData("redirect")]
    [InlineData("duplicate")]
    [InlineData("swapped")]
    [InlineData("adoption-only")]
    [InlineData("buildsAdoption")]
    [InlineData("platformAcceptance")]
    [InlineData("integrationQualification")]
    [InlineData("policy")]
    [InlineData("platform")]
    [InlineData("catalog")]
    [InlineData("cli")]
    [InlineData("tooling")]
    public async Task ValidateResultAuthenticatesOriginalExecutorAsync(string mutation)
    {
        using PlatformManifestTestWorkspace workspace = new();
        using CandidateGateFixture fixture = new("Hexalith/Hexalith.Memories", "memories");
        _ = await ValidateAttemptAsync(fixture, workspace, mutation).ConfigureAwait(true);
    }

    /// <summary>Two fresh release decisions use identical reviewed bytes and distinct authenticated evidence.</summary>
    /// <returns>Two successful public verdicts and refusal of the previous issuance.</returns>
    [Fact]
    public async Task FreshReleaseAttemptsBindSeparateEvidenceAsync()
    {
        using PlatformManifestTestWorkspace workspace = new();
        using CandidateGateFixture fixture = new("Hexalith/Hexalith.Memories", "memories");
        UseReleaseDispatch(fixture);
        (string request, CandidateGateConfiguration first) = await ValidateAttemptAsync(fixture, workspace, "dispatch").ConfigureAwait(true);
        fixture.CurrentAttempt = 2;
        fixture.Payload["attemptSequence"] = 2;
        fixture.Payload["runId"] = Guid.NewGuid().ToString("N");
        fixture.Payload["attemptId"] = Guid.NewGuid().ToString("N");
        _ = await Should.ThrowAsync<CandidatePolicyException>(() => fixture.Gate.ResolveAsync(request, TestContext.Current.CancellationToken)).ConfigureAwait(true);
        (_, CandidateGateConfiguration next) = await ValidateAttemptAsync(fixture, workspace, "dispatch").ConfigureAwait(true);
        first.ArtifactContentIdentities.ShouldBe(next.ArtifactContentIdentities);
        first.ArtifactEvidenceIdentity.ShouldNotBe(next.ArtifactEvidenceIdentity);
    }

    private static async Task<(string Request, CandidateGateConfiguration Enrolled)> ValidateAttemptAsync(CandidateGateFixture fixture, PlatformManifestTestWorkspace workspace, string mutation)
    {
        ToolQualificationFixture records = new();
        string request = fixture.Sign();
        CandidatePolicyBinding binding = await fixture.Gate.ResolveAsync(request, TestContext.Current.CancellationToken).ConfigureAwait(true);
        ExecutingToolIdentity original = await ToolQualificationFixture.CaptureAsync(records.Connect(fixture, fixture.Configuration), workspace.Root, mutation == "dispatch" ? binding with { Suite = Frozen(Vector()["Suite"]!, mutation) } : null).ConfigureAwait(true);
        records.Reads.ShouldBe(2);
        original.ContentIdentity.ShouldNotBe(ExecutingToolIdentity.Capture().ContentIdentity);
        (JsonObject descriptor, JsonObject result) = Evidence(binding, fixture.Context);
        JsonNode vector = records.Vector;
        JsonNode api = vector["api"]!;
        JsonNode active = vector["records"]!;
        JsonNode pins = vector["policy"]!["issuers"]!;
        JsonNode current = api["repos/Hexalith/Hexalith.Platform/actions/runs/301"]!;
        JsonNode tool = JsonSerializer.SerializeToNode(original.ToContract())!;
        string catalog = new('f', 40);
        string expected = "tool-qualification-authentication-unavailable";
        foreach (JsonObject document in new[] { descriptor, result })
        {
            document["bindings"]!["tool"] = tool.DeepClone();
            document["bindings"]!["environment"]!["catalog"]!["commit"] = catalog;
        }

        CandidateGateConfiguration enrolled = Observe(fixture.Configuration, descriptor, result, records, mutation);
        JsonNode review = vector["policy"]!["candidate"]!;
        switch (mutation)
        {
            case "malformed-id":
                expected = "contract-invalid";
                break;
            case "no-task":
                expected = "candidate-startup-task-required";
                break;
            case "no-timeout":
                expected = "candidate-deadline-required";
                break;
            case "review-missing":
                _ = vector["policy"]!.AsObject().Remove("candidate");
                break;
            case "review-revision":
                review["committedRevision"] = CandidateGateFixture.Head;
                break;
            case "review-acceptance":
                review["platformAcceptance"] = active["buildsAdoption"]!["recordDigest"]!.DeepClone();
                break;
            case "review-extra":
                review["entries"]!["Hexalith.Builds.Module.AppHost"] = review["entries"]!["Hexalith.McpCli"]!.DeepClone();
                break;
            case "review-entry":
                review["entries"]!["Hexalith.McpCli"] = "reviewed";
                break;
            case "review-reader":
                review["entries"]!["Hexalith.Platform.CatalogBuilder"] = review["entries"]!["Hexalith.McpCli"]!.DeepClone();
                expected = "artifact-identity-mismatch";
                break;
            case "review-runtime":
            case "review-deps":
                review[mutation == "review-runtime" ? "runtimeConfigSha256" : "depsSha256"] = new string('1', 64);
                expected = "artifact-identity-mismatch";
                break;
            case "host-source":
                expected = "artifact-identity-mismatch";
                break;
            case "dispatch":
            case "original":
                expected = "validated";
                break;
            case "capture":
            case "wrong-key":
                expected = "candidate-observation-authentication-unavailable";
                break;
            case "replay":
            case "report-change":
            case "both-suite":
                expected = "candidate-original-mismatch";
                break;
            case "absent-suite":
            case "wrong-selector":
                expected = "candidate-suite-enrollment-required";
                break;
            case "substitute-test":
                expected = "artifact-identity-mismatch";
                break;
            case "missing-source":
            case "stale-config":
            case "changed-config":
                expected = "candidate-suite-enrollment-mismatch";
                break;
            case "member":
            case "extra-member":
            case "both-dll":
                expected = "candidate-producer-proof-required";
                break;
            case "archive-pin":
            case "image-pin":
            case "entry-pin":
            case "wrong-pin":
            case "hide-gateway":
            case "role":
            case "frozen-client":
            case "no-client":
            case "no-reader":
            case "no-services":
            case "no-tests":
            case "prior-load":
            case "duplicate-entry":
                expected = "artifact-identity-mismatch";
                break;
            case "no-loads":
            case "no-artifacts":
                expected = "artifact-identities-required";
                break;
            case "baseline":
                expected = "candidate-required-diagnostics-only";
                break;
            case "duplicate-id":
            case "missing-id":
            case "extra-id":
            case "skipped-id":
            case "failed-id":
            case "replaced-id":
            case "empty-id":
                expected = "complete-required-suite-proof-required";
                break;
            case "suite":
                result["bindings"]!["suite"]!["completion"] = new JsonObject { ["state"] = "not-yet-populated" };
                expected = "complete-required-suite-proof-required";
                break;
            case "foreign-aggregate":
                enrolled = enrolled with { ArtifactEvidenceIdentity = "sha256:" + new string('9', 64) };
                expected = "candidate-producer-proof-required";
                break;
            case "producer":
            case "aggregate":
                expected = "candidate-producer-proof-required";
                break;
            case "inventory":
                expected = "candidate-build-inventory-required";
                break;
            case "origin":
                current["repository"]!["full_name"] = "Hexalith/Orders";
                break;
            case "workflow":
                current["path"] = ".github/workflows/ci.yml";
                break;
            case "workflow-bytes":
                api.AsObject().First(pair => pair.Key.Contains("/contents/.github/workflows/", StringComparison.Ordinal)).Value!["content"] = "WA==";
                break;
            case "attempt":
                current["run_attempt"] = 3;
                break;
            case "failed":
                current["conclusion"] = "failure";
                break;
            case "revision":
                current["head_sha"] = CandidateGateFixture.Head;
                break;
            case "artifact":
                api["repos/Hexalith/Hexalith.Builds/actions/artifacts/900"]!["id"] = 123;
                break;
            case "archive":
                vector["archives"]!["integrationQualification"] = "WA==";
                break;
            case "signer":
                pins["buildsAdoption"]!["key"] = pins["platformAcceptance"]!["key"]!.DeepClone();
                break;
            case "scope":
                vector["policy"]!["scope"]!["referenceCommit"] = CandidateGateFixture.Merge;
                break;
            case "release":
                vector["policy"]!["scope"]!["release"]!["version"] = "6.25.0";
                break;
            case "revoked":
            case "superseded":
                active["platformAcceptance"]!["status"] = mutation;
                break;
            case "redirect":
                records.Redirect = true;
                break;
            case "duplicate":
                active["extra"] = active["platformAcceptance"]!.DeepClone();
                break;
            case "swapped":
                tool["buildsAdoption"] = tool["platformAcceptance"]!.DeepClone();
                break;
            case "adoption-only":
                _ = active.AsObject().Remove("integrationQualification");
                _ = active.AsObject().Remove("platformAcceptance");
                break;
            case "policy":
                tool["integrationQualification"]!["policyId"] = "other";
                expected = "contract-invalid";
                break;
            case "platform":
                records.Platform = CandidateGateFixture.Base;
                break;
            case "catalog":
                catalog = CandidateGateFixture.Base;
                break;
            case "cli":
            case "tooling":
                string cli = Path.Combine(workspace.Root, "Hexalith.Builds.Module.Cli.dll");
                string tooling = Path.Combine(workspace.Root, "Hexalith.Builds.Tooling.dll");
                await File.WriteAllTextAsync(cli, mutation == "cli" ? "changed" : "original-cli", TestContext.Current.CancellationToken).ConfigureAwait(true);
                await File.WriteAllTextAsync(tooling, mutation == "tooling" ? "changed" : "original-tooling", TestContext.Current.CancellationToken).ConfigureAwait(true);
                ExecutingToolIdentity changed = ExecutingToolIdentity.Capture(original.Version, cli, tooling);
                tool = JsonSerializer.SerializeToNode((changed with { References = original.References }).ToContract())!;
                break;
            default:
                active.AsObject().Remove(mutation).ShouldBeTrue();
                break;
        }

        foreach (JsonObject document in new[] { descriptor, result })
        {
            document["bindings"]!["tool"] = tool.DeepClone();
            document["bindings"]!["environment"]!["catalog"]!["commit"] = catalog;
        }

        CandidateGateClient gate = records.Connect(fixture, enrolled);
        string before = Path.Combine(workspace.Root, "environment.json");
        string after = Path.Combine(workspace.Root, "result.json");
        await File.WriteAllTextAsync(before, descriptor.ToJsonString(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        await File.WriteAllTextAsync(after, result.ToJsonString(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        StringWriter output = new();
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable lifetime = output.ConfigureAwait(true);
        int exit = await ModuleCommandApplication.InvokeAsync(["validate-result", "--candidate-request", request, "--environment", before, "--result", after, "--output", "json"], output, TextWriter.Null, TestContext.Current.CancellationToken, compositionOptions: new("unused", "unused") { CandidateGateClientOverride = gate }).ConfigureAwait(true);
        if (mutation is "original" or "dispatch")
        {
            exit.ShouldBe(0, output.ToString());
            output.ToString().ShouldContain(expected);
            return (request, enrolled);
        }

        exit.ShouldBe((int)ToolExitCode.UsageOrManifest, mutation);
        output.ToString().ShouldContain("HXP301");
        output.ToString().ShouldContain(expected);
        if (mutation is "producer" or "member" or "both-dll" or "hide-gateway" or "role" or "frozen-client" or "duplicate-entry")
        {
            output.ToString().ShouldContain(MemoriesCandidate.Contracts);
        }

        if (mutation is "entry-pin" or "archive-pin" or "image-pin" or "substitute-test")
        {
            output.ToString().ShouldContain(mutation switch { "entry-pin" => "Hexalith.McpCli", "archive-pin" => "Hexalith.EventStore.Contracts", "image-pin" => "tenants", _ => MemoriesCandidate.Test });
        }

        if (mutation is "skipped-id" or "failed-id" or "duplicate-id")
        {
            output.ToString().ShouldContain(MemoriesCandidate.RequiredIds[0]);
        }

        return (request, enrolled);
    }
}