// <copyright file="SelectedRoutingCatalogSnapshotTests.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.ModuleTool.Tests;

using System.Diagnostics;
using System.Security.Cryptography;
using System.Text.Json;

using Hexalith.Builds.Tooling.Diagnostics;
using Hexalith.Builds.Tooling.Runtime;
using Hexalith.Builds.Tooling.Workspace;

using Shouldly;

using Xunit;

/// <summary>Checks pre-child held routing proof ownership without starting infrastructure.</summary>
public sealed class SelectedRoutingCatalogSnapshotTests
{
    private const string _activation = "{ \"activation\" : \"held-original\" }\n";

    private const string _canonical = """
            {
              "schemaVersion": 3, "generation": 1,
              "idempotency": [{ "secretStore": "secretstore", "logicalSecretName": "owner-key-ring",
                "secretMapGeneration": "v1", "activeDigestKeyGeneration": "v1",
                "keyMap": [{ "generation": "v1", "mapKey": "current-digest" }],
                "publicKeyId": "owner-public-v1",
                "contentDigest": "0000000000000000000000000000000000000000000000000000000000000000" }],
              "operations": [{ "requestSchema": { "type": "object", "properties": {
                "password": { "type": "string" }, "token": { "type": "string" }, "privateKey": { "type": "string" } } } }]
            }
            """;

    /// <summary>Requires the original descriptor identity and safe bounded workspace files.</summary>
    /// <param name="scenario">The identity, source or storage mutation.</param>
    /// <returns>The bounded ownership and retained-byte assertions.</returns>
    /// <exception cref="ArgumentNullException">The scenario is absent.</exception>
    [Theory]
    [InlineData("valid")]
    [InlineData("near-limit-valid")]
    [InlineData("missing-activation")]
    [InlineData("missing-preparation")]
    [InlineData("missing-metadata")]
    [InlineData("missing-closure")]
    [InlineData("missing-host")]
    [InlineData("wrong-closure-run")]
    [InlineData("failed-preparation")]
    [InlineData("wrong-environment")]
    [InlineData("wrong-instance")]
    [InlineData("wrong-builds-commit")]
    [InlineData("file-link")]
    [InlineData("broken-file-link")]
    [InlineData("directory-link")]
    [InlineData("oversized")]
    [InlineData("aggregate-size")]
    [InlineData("too-many-hosts")]
    [InlineData("invalid-host-name")]
    [InlineData("credential")]
    [InlineData("credential-key")]
    [InlineData("credential-assignment")]
    [InlineData("credential-container-private-key-array")]
    [InlineData("credential-container-private-key-object")]
    [InlineData("credential-container-access-token-array")]
    [InlineData("credential-container-access-token-object")]
    [InlineData("credential-container-client-secret-object")]
    [InlineData("known-value")]
    [InlineData("known-key")]
    [InlineData("known-schema-value")]
    [InlineData("schema-properties")]
    [InlineData("cancelled")]
    public async Task CapturedRoutingProofRequiresTheValidatedOwnedInstanceAsync(string scenario)
    {
        ArgumentNullException.ThrowIfNull(scenario);
        if (OperatingSystem.IsWindows() && scenario is "file-link" or "broken-file-link" or "directory-link")
        {
            return;
        }

        using NativeEndpointCredentialWorkspace workspace = new();
        CompositionRunPlan plan = CompositionTestFiles.CreatePlan(workspace.Root);
        string directory = Path.Combine(plan.Workspace, "platform-components", plan.EnvironmentId + "-catalog");
        await WriteRoutingProofAsync(plan, directory, scenario).ConfigureAwait(true);
        await WriteSourceFilesAsync(plan, scenario).ConfigureAwait(true);
        string outside = Path.Combine(workspace.Root, "outside.json");
        await File.WriteAllTextAsync(outside, "{\"outside\":true}", TestContext.Current.CancellationToken).ConfigureAwait(true);
        await MutateRoutingLinksAsync(workspace.Root, directory, outside, scenario).ConfigureAwait(true);
        await MutateRoutingBoundsAsync(directory, scenario).ConfigureAwait(true);
        string opaque = Convert.ToHexStringLower(RandomNumberGenerator.GetBytes(32));
        await MutateCredentialFieldsAsync(directory, scenario).ConfigureAwait(true);
        await MutateCredentialContainersAsync(directory, scenario, opaque).ConfigureAwait(true);
        await MutateKnownCredentialsAsync(directory, scenario, opaque).ConfigureAwait(true);
        await WriteSchemaDeclarationsAsync(directory, scenario).ConfigureAwait(true);
        byte[] descriptor = CreateDescriptor(plan, scenario);
        using CancellationTokenSource cancellation = CancellationTokenSource.CreateLinkedTokenSource(TestContext.Current.CancellationToken);
        if (scenario == "cancelled")
        {
            await cancellation.CancelAsync().ConfigureAwait(true);
        }

        await AssertSnapshotOutcomeAsync(plan, descriptor, directory, workspace.Root, scenario, opaque, cancellation.Token).ConfigureAwait(true);
        (await File.ReadAllTextAsync(outside, TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldBe("{\"outside\":true}");
    }

    /// <summary>A catalog directory alone never enrolls an optional native run in the Parties proof requirement.</summary>
    /// <returns>The optional admission and required-profile refusal assertions.</returns>
    [Fact]
    public async Task ExistingCatalogWithoutRequiredOwnerObservationsPreservesOptionalRunsAsync()
    {
        using NativeEndpointCredentialWorkspace workspace = new();
        CompositionRunPlan plan = CompositionTestFiles.CreatePlan(workspace.Root);
        string directory = Path.Combine(plan.Workspace, "platform-components", plan.EnvironmentId + "-catalog");
        _ = Directory.CreateDirectory(directory);
        await File.WriteAllTextAsync(Path.Combine(directory, "catalog.json"), "{}", TestContext.Current.CancellationToken).ConfigureAwait(true);
        (await SelectedRoutingCatalogSnapshot.ReadAsync(plan, [], TestContext.Current.CancellationToken, required: false).ConfigureAwait(true)).ShouldBeEmpty();
        byte[] descriptor = JsonSerializer.SerializeToUtf8Bytes(new
        {
            bindings = new { run = new { environmentId = plan.EnvironmentId }, environment = new { catalog = new { instanceId = plan.EnvironmentId + "-catalog", commit = new string('a', 40) } } },
        });
        _ = await Should.ThrowAsync<InvalidDataException>(() => SelectedRoutingCatalogSnapshot.ReadAsync(plan, descriptor, TestContext.Current.CancellationToken, required: true)).ConfigureAwait(true);
    }

    /// <summary>Preserves the existing native handoff for runs that have no routing catalog.</summary>
    /// <returns>The unchanged empty snapshot.</returns>
    [Fact]
    public async Task ACompositionWithoutARoutingCatalogAddsNoSnapshotsAsync()
    {
        using NativeEndpointCredentialWorkspace workspace = new();
        CompositionRunPlan plan = CompositionTestFiles.CreatePlan(workspace.Root);
        IReadOnlyDictionary<string, byte[]> captured = await SelectedRoutingCatalogSnapshot.ReadAsync(plan, [], TestContext.Current.CancellationToken).ConfigureAwait(true);
        captured.ShouldBeEmpty();
        await SelectedRoutingCatalogSnapshot.VerifyUnchangedAsync(plan, captured, TestContext.Current.CancellationToken).ConfigureAwait(true);
        _ = await Should.ThrowAsync<InvalidDataException>(() => SelectedRoutingCatalogSnapshot.ReadAsync(plan, [], TestContext.Current.CancellationToken, required: true)).ConfigureAwait(true);
    }

    /// <summary>Post-exit verification passes only when on-disk owner routing proofs still match the pre-launch snapshot.</summary>
    /// <param name="mutation">The post-capture on-disk mutation, or unchanged for the passing control.</param>
    /// <returns>The byte-for-byte drift, deletion, addition and link-replacement assertions.</returns>
    /// <exception cref="ArgumentNullException">The mutation name is absent.</exception>
    [Theory]
    [InlineData("unchanged")]
    [InlineData("modified-catalog")]
    [InlineData("modified-same-length")]
    [InlineData("modified-workspace-proof")]
    [InlineData("deleted-proof")]
    [InlineData("deleted-readback")]
    [InlineData("deleted-directory")]
    [InlineData("added-readback")]
    [InlineData("added-file")]
    [InlineData("added-directory")]
    [InlineData("file-link")]
    [InlineData("same-content-link")]
    [InlineData("directory-link")]
    [InlineData("cancelled")]
    public async Task PostExitVerificationDetectsOwnerRoutingProofDriftAsync(string mutation)
    {
        ArgumentNullException.ThrowIfNull(mutation);
        if (OperatingSystem.IsWindows() && mutation is "file-link" or "same-content-link" or "directory-link")
        {
            return;
        }

        using NativeEndpointCredentialWorkspace workspace = new();
        CompositionRunPlan plan = CompositionTestFiles.CreatePlan(workspace.Root);
        string directory = Path.Combine(plan.Workspace, "platform-components", plan.EnvironmentId + "-catalog");
        await WriteRoutingProofAsync(plan, directory, "valid").ConfigureAwait(true);
        await WriteSourceFilesAsync(plan, "valid").ConfigureAwait(true);
        byte[] descriptor = CreateDescriptor(plan, "valid");
        IReadOnlyDictionary<string, byte[]> captured = await SelectedRoutingCatalogSnapshot.ReadAsync(plan, descriptor, TestContext.Current.CancellationToken, required: true).ConfigureAwait(true);

        await MutatePostCaptureRoutingProofAsync(plan, directory, workspace.Root, mutation).ConfigureAwait(true);
        using CancellationTokenSource cancellation = CancellationTokenSource.CreateLinkedTokenSource(TestContext.Current.CancellationToken);
        if (mutation == "cancelled")
        {
            await cancellation.CancelAsync().ConfigureAwait(true);
        }

        if (mutation == "unchanged")
        {
            await SelectedRoutingCatalogSnapshot.VerifyUnchangedAsync(plan, captured, cancellation.Token).ConfigureAwait(true);
        }
        else if (mutation == "cancelled")
        {
            _ = await Should.ThrowAsync<OperationCanceledException>(() => SelectedRoutingCatalogSnapshot.VerifyUnchangedAsync(plan, captured, cancellation.Token)).ConfigureAwait(true);
        }
        else
        {
            _ = await Should.ThrowAsync<InvalidDataException>(() => SelectedRoutingCatalogSnapshot.VerifyUnchangedAsync(plan, captured, cancellation.Token)).ConfigureAwait(true);
        }
    }

    /// <summary>Verifies private Platform side files alongside the public evidence without archiving them.</summary>
    /// <param name="name">The Platform receipt to change after capture.</param>
    /// <returns>The initial equivalence, drift and archive checks.</returns>
    [Theory]
    [InlineData("owner.ready.json")]
    [InlineData("owner.observation.json")]
    [InlineData("native-scope.json")]
    [InlineData("preparation-progress.json")]
    [InlineData("current-reader-receipt.json")]
    [InlineData("current-owner-observation.json")]
    [InlineData("released-images.json")]
    public async Task PlatformObservationsAreImmutableAndPrivateAsync(string name)
    {
        ArgumentNullException.ThrowIfNull(name);
        using NativeEndpointCredentialWorkspace workspace = new();
        CompositionRunPlan plan = CompositionTestFiles.CreatePlan(workspace.Root);
        string directory = Path.Combine(plan.Workspace, "platform-components", plan.EnvironmentId + "-catalog");
        await WriteRoutingProofAsync(plan, directory, "valid").ConfigureAwait(true);
        await WriteSourceFilesAsync(plan, "valid").ConfigureAwait(true);
        CancellationToken token = TestContext.Current.CancellationToken;
        string path = Path.Combine(directory, name);
        await File.WriteAllTextAsync(path, "[1]", token).ConfigureAwait(true);
        byte[] descriptor = CreateDescriptor(plan, "valid");
        IReadOnlyDictionary<string, byte[]> captured = await SelectedRoutingCatalogSnapshot.ReadAsync(plan, descriptor, token, required: true).ConfigureAwait(true);
        await SelectedRoutingCatalogSnapshot.VerifyUnchangedAsync(plan, captured, token).ConfigureAwait(true);
        captured.Keys.ShouldNotContain(name);
        await File.WriteAllTextAsync(path, "[2]", token).ConfigureAwait(true);
        _ = await Should.ThrowAsync<InvalidDataException>(() => SelectedRoutingCatalogSnapshot.VerifyUnchangedAsync(plan, captured, token)).ConfigureAwait(true);
        File.Delete(path);
        _ = await Should.ThrowAsync<InvalidDataException>(() => SelectedRoutingCatalogSnapshot.VerifyUnchangedAsync(plan, captured, token)).ConfigureAwait(true);
        await AssertRetainedProofAsync(plan, descriptor, captured, directory, workspace.Root, token).ConfigureAwait(true);
        Directory.GetFiles(workspace.Root, name, SearchOption.AllDirectories).ShouldBeEmpty();
    }

    /// <summary>Refuses unrelated hosts and applies the same inspection to Platform receipts.</summary>
    /// <returns>The host inventory and inspection results.</returns>
    [Fact]
    public async Task PlatformObservationsRequireSelectedHostAndSafeContentAsync()
    {
        using NativeEndpointCredentialWorkspace workspace = new();
        CompositionRunPlan plan = CompositionTestFiles.CreatePlan(workspace.Root);
        string directory = Path.Combine(plan.Workspace, "platform-components", plan.EnvironmentId + "-catalog");
        await WriteRoutingProofAsync(plan, directory, "valid").ConfigureAwait(true);
        await WriteSourceFilesAsync(plan, "valid").ConfigureAwait(true);
        CancellationToken token = TestContext.Current.CancellationToken;
        byte[] descriptor = CreateDescriptor(plan, "valid");
        await File.WriteAllTextAsync(Path.Combine(directory, "unselected.ready.json"), "{}", token).ConfigureAwait(true);
        IReadOnlyDictionary<string, byte[]> captured = await SelectedRoutingCatalogSnapshot.ReadAsync(plan, descriptor, token, required: true).ConfigureAwait(true);
        _ = await Should.ThrowAsync<InvalidDataException>(() => SelectedRoutingCatalogSnapshot.VerifyUnchangedAsync(plan, captured, token)).ConfigureAwait(true);
        await File.WriteAllTextAsync(Path.Combine(directory, "owner.ready.json"), """{"value":"private-sample"}""", token).ConfigureAwait(true);
        _ = await Should.ThrowAsync<InvalidDataException>(() => SelectedRoutingCatalogSnapshot.ReadAsync(plan, descriptor, token, required: true, knownCredentials: ["private-sample"])).ConfigureAwait(true);
    }

    /// <summary>Owner baseline capture reads the immutable proofs once before admission and validates attached descriptors against that baseline.</summary>
    /// <returns>The owner baseline capture and attached descriptor validation assertions.</returns>
    [Fact]
    public async Task ReadOwnerBaselineCapturesAndValidatesAttachedDescriptorsAsync()
    {
        using NativeEndpointCredentialWorkspace workspace = new();
        CompositionRunPlan plan = CompositionTestFiles.CreatePlan(workspace.Root);
        SourceMapping mapping = CompositionTestFiles.CreatePlatformMapping(workspace.Root) with
        {
            PlatformIdentity = new PlatformIdentity(new string('a', 40), new string('a', 40), new string('a', 40), workspace.Root, null, new string('a', 40), null, "offline-fixture", true),
        };
        plan = plan with { SourceMapping = mapping };
        string directory = Path.Combine(plan.Workspace, "platform-components", plan.EnvironmentId + "-catalog");
        await WriteRoutingProofAsync(plan, directory, "valid").ConfigureAwait(true);
        await WriteSourceFilesAsync(plan, "valid").ConfigureAwait(true);

        (await SelectedRoutingCatalogSnapshot.ReadOwnerAsync(plan, TestContext.Current.CancellationToken, required: false).ConfigureAwait(true)).ShouldBeEmpty();
        IReadOnlyDictionary<string, byte[]> baseline = await SelectedRoutingCatalogSnapshot.ReadOwnerAsync(plan, TestContext.Current.CancellationToken, required: true).ConfigureAwait(true);
        baseline.Count.ShouldBe(10);

        DateTimeOffset now = DateTimeOffset.UtcNow;
        string attachedRunId = CompositionRunPlanFactory.NewRunId();
        AttachedSuiteIdentity attached = new(
            new(CompositionRunPlanFactory.NewRunId(), plan.EnvironmentId, plan.RunId, attachedRunId, 60, now, 60, now.AddSeconds(60)),
            CompositionRunPlanFactory.NewRunId(),
            AttachedSuiteIdentity.WorkspaceFor(plan.Workspace, attachedRunId),
            Path.Combine(workspace.Root, "attached-diagnostics"));
        byte[] validAttachedDescriptor = JsonSerializer.SerializeToUtf8Bytes(new
        {
            bindings = new
            {
                run = new { ownerRunId = plan.RunId, runId = attachedRunId, role = "attached", environmentId = plan.EnvironmentId },
                environment = new { catalog = new { instanceId = plan.EnvironmentId + "-catalog", commit = new string('a', 40) } },
            },
        });
        SelectedRoutingCatalogSnapshot.ValidateDescriptorForSnapshot(plan, validAttachedDescriptor, baseline, attached);

        byte[] wrongCommitDescriptor = JsonSerializer.SerializeToUtf8Bytes(new
        {
            bindings = new
            {
                run = new { ownerRunId = plan.RunId, runId = attachedRunId, role = "attached", environmentId = plan.EnvironmentId },
                environment = new { catalog = new { instanceId = plan.EnvironmentId + "-catalog", commit = new string('b', 40) } },
            },
        });
        _ = Should.Throw<InvalidDataException>(() => SelectedRoutingCatalogSnapshot.ValidateDescriptorForSnapshot(plan, wrongCommitDescriptor, baseline, attached));
        _ = Should.Throw<InvalidDataException>(() => SelectedRoutingCatalogSnapshot.ValidateDescriptorForSnapshot(plan, validAttachedDescriptor, SelectedRoutingCatalogSnapshot.Empty, attached));
        _ = await Should.ThrowAsync<InvalidDataException>(() => SelectedRoutingCatalogSnapshot.ReadOwnerAsync(plan with { SourceMapping = null }, TestContext.Current.CancellationToken, required: true)).ConfigureAwait(true);
    }

    private static async Task MutatePostCaptureRoutingProofAsync(CompositionRunPlan plan, string directory, string root, string mutation)
    {
        if (mutation is "unchanged" or "cancelled")
        {
            return;
        }

        switch (mutation)
        {
            case "modified-catalog":
                await File.WriteAllTextAsync(Path.Combine(directory, "catalog.json"), "{\"tampered\":true}", TestContext.Current.CancellationToken).ConfigureAwait(true);
                break;
            case "modified-same-length":
                await File.WriteAllTextAsync(Path.Combine(directory, "activation.json"), _activation.Replace("held-original", "held-tampered", StringComparison.Ordinal), TestContext.Current.CancellationToken).ConfigureAwait(true);
                break;
            case "modified-workspace-proof":
                await File.WriteAllTextAsync(Path.Combine(plan.Workspace, "source-mapping", "mapping.json"), "{\"tampered\":true}", TestContext.Current.CancellationToken).ConfigureAwait(true);
                break;
            case "deleted-proof":
                File.Delete(Path.Combine(directory, "activation.json"));
                break;
            case "deleted-readback":
                File.Delete(Path.Combine(directory, "owner.committed.json"));
                break;
            case "deleted-directory":
                Directory.Delete(directory, recursive: true);
                break;
            case "added-readback":
                await File.WriteAllTextAsync(Path.Combine(directory, "rogue.committed.json"), "{}", TestContext.Current.CancellationToken).ConfigureAwait(true);
                break;
            case "added-file":
                await File.WriteAllTextAsync(Path.Combine(directory, "unexpected.json"), "{}", TestContext.Current.CancellationToken).ConfigureAwait(true);
                break;
            case "added-directory":
                _ = Directory.CreateDirectory(Path.Combine(directory, "unexpected"));
                break;
            case "file-link":
            case "same-content-link":
                string target = mutation == "same-content-link"
                    ? Path.Combine(plan.Workspace, "activation-copy.json")
                    : Path.Combine(root, "outside-activation.json");
                await File.WriteAllTextAsync(target, _activation, TestContext.Current.CancellationToken).ConfigureAwait(true);
                string activationPath = Path.Combine(directory, "activation.json");
                File.Delete(activationPath);
                _ = File.CreateSymbolicLink(activationPath, target);
                break;
            case "directory-link":
                string copy = Path.Combine(root, "copied-catalog");
                _ = Directory.CreateDirectory(copy);
                foreach (string file in Directory.GetFiles(directory))
                {
                    File.Copy(file, Path.Combine(copy, Path.GetFileName(file)));
                }

                Directory.Delete(directory, recursive: true);
                _ = Directory.CreateSymbolicLink(directory, copy);
                break;
            default:
                throw new ArgumentOutOfRangeException(nameof(mutation), mutation, "Unsupported post-capture routing proof mutation.");
        }
    }

    private static async Task WriteRoutingProofAsync(CompositionRunPlan plan, string directory, string scenario)
    {
        _ = Directory.CreateDirectory(directory);
        foreach (string name in new[] { "catalog.json", "receipt.json", "activation.json", "metadata-http.json", "preparation.json", "owner.committed.json" })
        {
            await File.WriteAllTextAsync(Path.Combine(directory, name), "{}", TestContext.Current.CancellationToken).ConfigureAwait(true);
        }

        await File.WriteAllTextAsync(Path.Combine(directory, "activation.json"), _activation, TestContext.Current.CancellationToken).ConfigureAwait(true);
        await File.WriteAllTextAsync(Path.Combine(directory, "selected-closure.json"), JsonSerializer.Serialize(new { RunId = scenario == "wrong-closure-run" ? new string('f', 32) : plan.RunId, hosts = new[] { new { ResourceId = "owner", AppId = "owner" } } }), TestContext.Current.CancellationToken).ConfigureAwait(true);
        await File.WriteAllTextAsync(Path.Combine(directory, "preparation.json"), JsonSerializer.Serialize(new { plan.RunId, routingCatalogMetadataObserved = scenario != "failed-preparation" }), TestContext.Current.CancellationToken).ConfigureAwait(true);
        await File.WriteAllTextAsync(Path.Combine(directory, "metadata-http.json"), "{\"method\":\"GET\",\"path\":\"/api/v1/routing/catalog\",\"status\":200}", TestContext.Current.CancellationToken).ConfigureAwait(true);
        if (scenario.StartsWith("missing-", StringComparison.Ordinal))
        {
            string missing = scenario switch
            {
                "missing-activation" => "activation.json",
                "missing-preparation" => "preparation.json",
                "missing-metadata" => "metadata-http.json",
                "missing-closure" => "selected-closure.json",
                _ => "owner.committed.json",
            };
            File.Delete(Path.Combine(directory, missing));
        }

        await File.WriteAllTextAsync(Path.Combine(directory, "catalog.json"), _canonical, TestContext.Current.CancellationToken).ConfigureAwait(true);
    }

    private static async Task WriteSourceFilesAsync(CompositionRunPlan plan, string scenario)
    {
        string mapping = Path.Combine(plan.Workspace, "source-mapping");
        _ = Directory.CreateDirectory(mapping);
        await File.WriteAllTextAsync(Path.Combine(mapping, "mapping.json"), "{}", TestContext.Current.CancellationToken).ConfigureAwait(true);
        await File.WriteAllTextAsync(Path.Combine(mapping, "catalog-versions.json"), JsonSerializer.Serialize(new { CatalogCommit = new string(scenario == "wrong-builds-commit" ? 'b' : 'a', 40) }), TestContext.Current.CancellationToken).ConfigureAwait(true);
        string assets = Path.Combine(plan.Workspace, "platform-components", "catalog-reader", "obj");
        _ = Directory.CreateDirectory(assets);
        await File.WriteAllTextAsync(Path.Combine(assets, "project.assets.json"), "{}", TestContext.Current.CancellationToken).ConfigureAwait(true);
    }

    private static async Task MutateRoutingLinksAsync(string root, string directory, string outside, string scenario)
    {
        if (scenario is "file-link" or "broken-file-link")
        {
            File.Delete(Path.Combine(directory, "metadata-http.json"));
            _ = File.CreateSymbolicLink(Path.Combine(directory, "metadata-http.json"), scenario == "broken-file-link" ? outside + ".missing" : outside);
        }

        if (scenario == "directory-link")
        {
            Directory.Delete(directory, recursive: true);
            string external = Path.Combine(root, "outside-directory");
            _ = Directory.CreateDirectory(external);
            await File.WriteAllTextAsync(Path.Combine(external, "catalog.json"), "{}", TestContext.Current.CancellationToken).ConfigureAwait(true);
            _ = Directory.CreateSymbolicLink(directory, external);
        }
    }

    private static async Task MutateRoutingBoundsAsync(string directory, string scenario)
    {
        if (scenario == "oversized")
        {
            await File.WriteAllTextAsync(Path.Combine(directory, "metadata-http.json"), "{\"padding\":\"" + new string('x', SelectedRoutingCatalogSnapshot.MaximumFileBytes) + "\"}", TestContext.Current.CancellationToken).ConfigureAwait(true);
        }

        if (scenario == "aggregate-size")
        {
            foreach (string name in new[] { "metadata-http.json", "preparation.json", "receipt.json", "catalog.json", "owner.committed.json" })
            {
                await File.WriteAllTextAsync(Path.Combine(directory, name), JsonSerializer.Serialize(new { padding = new string('x', 7 * 1024 * 1024) }), TestContext.Current.CancellationToken).ConfigureAwait(true);
            }
        }

        if (scenario == "too-many-hosts")
        {
            for (int index = 0; index < 65; index++)
            {
                await File.WriteAllTextAsync(Path.Combine(directory, "owner-" + index + ".committed.json"), "{}", TestContext.Current.CancellationToken).ConfigureAwait(true);
            }
        }

        if (scenario == "invalid-host-name")
        {
            await File.WriteAllTextAsync(Path.Combine(directory, "..committed.json"), "{}", TestContext.Current.CancellationToken).ConfigureAwait(true);
        }

        if (scenario == "near-limit-valid")
        {
            await File.WriteAllTextAsync(Path.Combine(directory, "metadata-http.json"), JsonSerializer.Serialize(new { method = "GET", path = "/api/v1/routing/catalog", status = 200, body = new { schema = new string('x', 4 * 1024 * 1024) } }), TestContext.Current.CancellationToken).ConfigureAwait(true);
        }
    }

    private static async Task MutateCredentialFieldsAsync(string directory, string scenario)
    {
        if (scenario == "credential")
        {
            await File.WriteAllTextAsync(Path.Combine(directory, "metadata-http.json"), JsonSerializer.Serialize(new { password = Convert.ToHexStringLower(RandomNumberGenerator.GetBytes(32)) }), TestContext.Current.CancellationToken).ConfigureAwait(true);
        }

        if (scenario is "credential-key" or "credential-assignment")
        {
            string material = Convert.ToHexStringLower(RandomNumberGenerator.GetBytes(32));
            Dictionary<string, string> payload = new(StringComparer.Ordinal)
            {
                [scenario == "credential-key" ? "privateKey" : "diagnostic"] = scenario == "credential-key" ? material : "password=" + material,
            };
            await File.WriteAllTextAsync(Path.Combine(directory, "metadata-http.json"), JsonSerializer.Serialize(payload), TestContext.Current.CancellationToken).ConfigureAwait(true);
        }
    }

    private static async Task MutateCredentialContainersAsync(string directory, string scenario, string opaque)
    {
        if (scenario.StartsWith("credential-container-", StringComparison.Ordinal))
        {
            string key = scenario switch
            {
                _ when scenario.Contains("private-key", StringComparison.Ordinal) => "privateKey",
                _ when scenario.Contains("access-token", StringComparison.Ordinal) => "accessToken",
                _ => "client_secret",
            };
            object payload = scenario.EndsWith("array", StringComparison.Ordinal) ? new[] { opaque } : new { material = opaque };
            await File.WriteAllTextAsync(Path.Combine(directory, "receipt.json"), JsonSerializer.Serialize(new Dictionary<string, object> { [key] = payload }), TestContext.Current.CancellationToken).ConfigureAwait(true);
        }
    }

    private static async Task MutateKnownCredentialsAsync(string directory, string scenario, string opaque)
    {
        if (scenario is "known-value" or "known-key" or "known-schema-value")
        {
            string content = scenario switch
            {
                "known-key" => "{\"\\u" + ((int)opaque[0]).ToString("x4", System.Globalization.CultureInfo.InvariantCulture) + opaque[1..] + "\":true}",
                "known-schema-value" => JsonSerializer.Serialize(new { requestSchema = new { properties = new { accessToken = new { type = "string", @default = opaque } } } }),
                _ => JsonSerializer.Serialize(new { observation = "prefix-" + opaque + "-suffix" }),
            };
            using JsonDocument plain = JsonDocument.Parse(content);
            SelectedMetadataSafety.IsSafe(plain.RootElement).ShouldBeTrue("The opaque run value has no credential pattern.");
            await File.WriteAllTextAsync(Path.Combine(directory, "receipt.json"), content, TestContext.Current.CancellationToken).ConfigureAwait(true);
        }
    }

    private static async Task WriteSchemaDeclarationsAsync(string directory, string scenario)
    {
        if (scenario == "schema-properties")
        {
            const string schemaDeclarations = """
                {"requestSchema":{"type":"object","properties":{"privateKey":{"type":"object","properties":{"bytes":{"type":"string"}}}}},
                 "resultSchema":{"type":"object","properties":{"accessToken":{"type":"array","items":{"type":"string"}},"clientSecret":{"type":"string"}}}}
                """;
            await File.WriteAllTextAsync(Path.Combine(directory, "receipt.json"), schemaDeclarations, TestContext.Current.CancellationToken).ConfigureAwait(true);
        }
    }

    private static byte[] CreateDescriptor(CompositionRunPlan plan, string scenario)
    {
        return JsonSerializer.SerializeToUtf8Bytes(new
        {
            bindings = new
            {
                run = new
                {
                    ownerRunId = plan.RunId,
                    runId = plan.RunId,
                    role = "owner",
                    environmentId = scenario == "wrong-environment" ? new string('f', 32) : plan.EnvironmentId,
                },
                environment = new { catalog = new { instanceId = scenario == "wrong-instance" ? "another-catalog" : plan.EnvironmentId + "-catalog", commit = new string('a', 40) } },
            },
        });
    }

    private static async Task AssertSnapshotOutcomeAsync(CompositionRunPlan plan, byte[] descriptor, string directory, string root, string scenario, string opaque, CancellationToken cancellationToken)
    {
        IReadOnlyList<string> knownCredentials = scenario.StartsWith("known-", StringComparison.Ordinal) ? [opaque] : [];
        if (scenario is "valid" or "near-limit-valid" or "schema-properties")
        {
            IReadOnlyDictionary<string, byte[]> captured = await SelectedRoutingCatalogSnapshot.ReadAsync(plan, descriptor, cancellationToken, required: true, knownCredentials: knownCredentials).ConfigureAwait(true);
            await AssertRetainedProofAsync(plan, descriptor, captured, directory, root, cancellationToken).ConfigureAwait(true);
        }
        else if (scenario == "cancelled")
        {
            _ = await Should.ThrowAsync<OperationCanceledException>(() => SelectedRoutingCatalogSnapshot.ReadAsync(plan, descriptor, cancellationToken, required: true, knownCredentials: knownCredentials)).ConfigureAwait(true);
        }
        else
        {
            _ = await Should.ThrowAsync<InvalidDataException>(() => SelectedRoutingCatalogSnapshot.ReadAsync(plan, descriptor, cancellationToken, required: true, knownCredentials: knownCredentials)).ConfigureAwait(true);
        }
    }

    private static async Task AssertRetainedProofAsync(CompositionRunPlan plan, byte[] descriptor, IReadOnlyDictionary<string, byte[]> captured, string directory, string root, CancellationToken cancellationToken)
    {
        captured.Count.ShouldBe(10);
        captured.Keys.ShouldContain("selected-closure.json");
        captured.Keys.ShouldContain("reader-assets.json");
        captured.Keys.ShouldContain("mapping.json");
        captured.Keys.ShouldContain("catalog-versions.json");
        await File.WriteAllTextAsync(Path.Combine(directory, "catalog.json"), "{\"changedByChild\":true}", TestContext.Current.CancellationToken).ConfigureAwait(true);
        await File.WriteAllTextAsync(Path.Combine(directory, "activation.json"), "{\"changedByChild\":true}", TestContext.Current.CancellationToken).ConfigureAwait(true);
        Directory.Delete(directory, recursive: true);
        System.Text.Encoding.UTF8.GetString(captured["catalog.json"]).ShouldBe(_canonical);
        System.Text.Encoding.UTF8.GetString(captured["activation.json"]).ShouldBe(_activation);
        captured.Keys.ShouldNotContain(NativeTestHandoff.EndpointCredentialsFileName);
        DateTimeOffset now = DateTimeOffset.UtcNow;
        ModuleTestSelection selected = new("sample", "catalog-proof", "python3", "entry.py", new string('a', 64), new string('b', 64), 30, 5, now, now.AddSeconds(30), now.AddSeconds(31), "package");
        plan = plan with { SelectedTest = selected, ExecutionTiming = ModuleTestExecutionTiming.Start(selected, now) };
        using Process host = new();
        CompositionRunSession session = new(plan, new CompositionReadiness(CompositionReadiness.SupportedSchema, plan.RunId, new Uri("http://localhost:1"), null, []), Convert.ToHexStringLower(RandomNumberGenerator.GetBytes(32)), host);
        NativeTestExecutionResult inspected = new(new ToolCommandResult("passed", ToolOutcome.Passed(), []), null, null) { RoutingCatalogSnapshot = captured };
        string durable = Path.Combine(root, "durable");
        NativeTestExecutionResult archived = await NativeTestExecutor.ArchiveSelectedAsync(inspected, session, descriptor, durable, cancellationToken).ConfigureAwait(true);
        archived.Result.Diagnostics.ShouldBeEmpty();
        string identity = Convert.ToHexStringLower(SHA256.HashData(System.Text.Encoding.UTF8.GetBytes(selected.Name)));
        foreach (KeyValuePair<string, byte[]> file in captured)
        {
            foreach (string destination in new[] { durable, Path.Combine(durable, "entries", identity), Path.Combine(plan.Workspace, "native-tests", identity) })
            {
                (await File.ReadAllBytesAsync(Path.Combine(destination, "routing-catalog", file.Key), TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldBe(file.Value);
            }
        }
    }
}
