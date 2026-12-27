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
    [InlineData("suite")]
    [InlineData("producer")]
    [InlineData("inventory")]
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
        using CandidateGateFixture fixture = new();
        ToolQualificationFixture records = new();
        string request = fixture.Sign();
        CandidatePolicyBinding binding = await fixture.Gate.ResolveAsync(request, TestContext.Current.CancellationToken).ConfigureAwait(true);
        ExecutingToolIdentity original = await ToolQualificationFixture.CaptureAsync(records.Connect(fixture, fixture.Configuration), workspace.Root).ConfigureAwait(true);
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
        switch (mutation)
        {
            case "original":
                expected = "candidate-observation-authentication-unavailable";
                break;
            case "suite":
                result["bindings"]!["suite"]!["completion"] = new JsonObject { ["state"] = "not-yet-populated" };
                expected = "complete-required-suite-proof-required";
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

        JsonElement bindings = JsonSerializer.SerializeToElement(result["bindings"]);
        CandidateGateConfiguration enrolled = fixture.Configuration with
        {
            Artifacts = mutation == "inventory" ? null : [new("Orders", "contracts", "1.0.0", _consumers.ToDictionary(c => c, StringComparer.Ordinal), "Orders.csproj", null)],
            ArtifactContentIdentities = mutation == "producer" ? null : new Dictionary<string, string>(StringComparer.Ordinal) { ["Orders"] = "sha256:" + new string('1', 64) },
            ArtifactEvidenceIdentity = mutation == "aggregate" ? null : CandidateArtifactMap.EvidenceIdentity(bindings),
        };
        CandidateGateClient gate = records.Connect(fixture, enrolled);
        string before = Path.Combine(workspace.Root, "environment.json");
        string after = Path.Combine(workspace.Root, "result.json");
        await File.WriteAllTextAsync(before, descriptor.ToJsonString(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        await File.WriteAllTextAsync(after, result.ToJsonString(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        StringWriter output = new();
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable lifetime = output.ConfigureAwait(true);
        int exit = await ModuleCommandApplication.InvokeAsync(["validate-result", "--candidate-request", request, "--environment", before, "--result", after, "--output", "json"], output, TextWriter.Null, TestContext.Current.CancellationToken, compositionOptions: new("unused", "unused") { CandidateGateClientOverride = gate }).ConfigureAwait(true);
        exit.ShouldBe((int)ToolExitCode.UsageOrManifest);
        output.ToString().ShouldContain("HXP301");
        output.ToString().ShouldContain(expected);
        if (mutation == "producer")
        {
            output.ToString().ShouldContain("Orders");
        }
    }
}
