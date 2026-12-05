// <copyright file="PlannedAttachedSuiteExecutionTests.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.ModuleTool.Tests;

using System.Diagnostics;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;

using Hexalith.Builds.ModuleTool.Cli;
using Hexalith.Builds.Tooling.Diagnostics;
using Hexalith.Builds.Tooling.Manifest;
using Hexalith.Builds.Tooling.Runtime;
using Hexalith.Builds.Tooling.TestEnvironment;
using Hexalith.Builds.Tooling.Workspace;

using Shouldly;

using Xunit;

/// <summary>Verifies <c>--attach-profile</c> live-owner attachment, prepared native build reuse, failure/expiry/cancellation, and refusals.</summary>
[Collection(nameof(PlatformManifestTestGrouping))]
public sealed class PlannedAttachedSuiteExecutionTests
{
    private static readonly JsonSerializerOptions _camelCaseJson = new() { PropertyNamingPolicy = JsonNamingPolicy.CamelCase };

    /// <summary>Runs owner and planned attached profiles against one sealed PreparedNativeBuild with zero restore/compile and real admission/JWT/descriptor.</summary>
    /// <param name="ci">Whether the owner executes under CI policy.</param>
    /// <param name="packageMode">Whether the profiles execute in package mode.</param>
    /// <returns>The live-owner planned attachment assertions.</returns>
    [Theory]
    [InlineData(true, true)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(false, false)]
    public async Task PlannedAttachedProfileReusesPreparedNativeBuildWithZeroCompileAsync(bool ci, bool packageMode)
    {
        if (!OperatingSystem.IsLinux())
        {
            Assert.Skip("The fake dotnet launcher uses a POSIX shell script.");
        }

        using PlatformManifestTestWorkspace workspace = new();
        Dictionary<string, string?> previous = ci ? EnterCiContext() : EnterLocalContext();
        try
        {
            string modeName = packageMode ? "package" : "source";
            string suffix = packageMode ? "package" : "suite";
            using Fixture fixture = await Fixture.CreateAsync(workspace, ci: ci, withCredentials: true, packageMode: packageMode).ConfigureAwait(true);
            (int exit, JsonElement output) = await fixture.InvokeAsync(
                ["test", "--manifest", fixture.Manifest, "--mode", modeName, "--profile", "lifecycle-" + suffix, "--attach-profile", "attached-lifecycle-" + suffix, "--output", "json"],
                TestContext.Current.CancellationToken).ConfigureAwait(true);

            exit.ShouldBe(0, output.GetRawText());
            string ownerRunId = output.GetProperty("runId").GetString().ShouldNotBeNull();
            JsonElement attachedResults = output.GetProperty("attachedResults");
            attachedResults.GetArrayLength().ShouldBe(1);
            JsonElement attachedEntry = attachedResults[0];
            attachedEntry.GetProperty("profile").GetString().ShouldBe("attached-lifecycle-" + suffix);
            attachedEntry.GetProperty("status").GetString().ShouldBe("completed");
            attachedEntry.GetProperty("outcome").GetProperty("exitCode").GetString().ShouldBe("Success");
            string attachedRunId = attachedEntry.GetProperty("runId").GetString().ShouldNotBeNull();
            attachedRunId.ShouldNotBe(ownerRunId);

            // Prove zero dotnet restore or build invocations across both profiles: only direct prepared DLL launches occurred.
            string[] invocations = await File.ReadAllLinesAsync(fixture.InvocationsLog, TestContext.Current.CancellationToken).ConfigureAwait(true);
            invocations.Length.ShouldBe(2);
            invocations.ShouldAllBe(line => !line.Contains("restore", StringComparison.OrdinalIgnoreCase) && !line.Contains("build", StringComparison.OrdinalIgnoreCase));
            invocations[0].ShouldContain("/prepared-test-");
            invocations[0].ShouldContain("/Lifecycle.Tests.dll");
            invocations[1].ShouldContain("/prepared-test-");
            invocations[1].ShouldContain("/Attached.Tests.dll");

            // Verify real admission, narrowed JWT, private credentials, and TestEnvironmentDescriptor for the attached run.
            JsonElement observed = JsonElement.Parse(await File.ReadAllTextAsync(Path.Combine(workspace.Root, "observed-" + attachedRunId + ".json"), TestContext.Current.CancellationToken).ConfigureAwait(true));
            observed.GetProperty("jti").GetString().ShouldBe("g4-attached-tests:" + attachedRunId);
            observed.GetProperty("credentialsRunId").GetString().ShouldBe(attachedRunId);
            JsonElement descriptor = JsonElement.Parse(await File.ReadAllTextAsync(Path.Combine(workspace.Root, "descriptor-" + attachedRunId + ".json"), TestContext.Current.CancellationToken).ConfigureAwait(true));
            descriptor.GetProperty("bindings").GetProperty("run").GetProperty("role").GetString().ShouldBe("attached");
            descriptor.GetProperty("bindings").GetProperty("run").GetProperty("ownerRunId").GetString().ShouldBe(ownerRunId);
            descriptor.GetProperty("bindings").GetProperty("run").GetProperty("runId").GetString().ShouldBe(attachedRunId);
            descriptor.GetProperty("bindings").GetProperty("environment").GetProperty("mode").GetString().ShouldBe(modeName);
            JsonElement hold = descriptor.GetProperty("bindings").GetProperty("attachments").GetProperty("holds").EnumerateArray().Single(item => item.GetProperty("attachedRunId").GetString() == attachedRunId);
            hold.GetProperty("originalAttachmentRequestId").GetString().ShouldNotBeNullOrWhiteSpace();
            DateTimeOffset holdExpiry = hold.GetProperty("expiresAt").GetDateTimeOffset();
            DateTimeOffset.FromUnixTimeSeconds(observed.GetProperty("exp").GetInt64()).ShouldBeLessThanOrEqualTo(holdExpiry);

            // Verify both owner and attached test-result.json and TRX reports are valid and retained.
            string ownerResultPath = output.GetProperty("testResultPath").GetString().ShouldNotBeNull();
            string attachedResultPath = attachedEntry.GetProperty("testResultPath").GetString().ShouldNotBeNull();
            TestEnvironmentContractReader.ReadResult(ownerResultPath, TestContext.Current.CancellationToken).IsValid.ShouldBeTrue();
            TestEnvironmentContractReader.ReadResult(attachedResultPath, TestContext.Current.CancellationToken).IsValid.ShouldBeTrue();
            JsonElement ownerResultDoc = JsonElement.Parse(await File.ReadAllTextAsync(ownerResultPath, TestContext.Current.CancellationToken).ConfigureAwait(true));
            JsonElement attachedResultDoc = JsonElement.Parse(await File.ReadAllTextAsync(attachedResultPath, TestContext.Current.CancellationToken).ConfigureAwait(true));
            ownerResultDoc.GetProperty("bindings").GetProperty("environment").GetProperty("mode").GetString().ShouldBe(modeName);
            attachedResultDoc.GetProperty("bindings").GetProperty("environment").GetProperty("mode").GetString().ShouldBe(modeName);
            ownerResultDoc.GetProperty("terminal").GetProperty("outcome").GetString().ShouldBe("passed");
            attachedResultDoc.GetProperty("terminal").GetProperty("outcome").GetString().ShouldBe("passed");
            ownerResultDoc.GetProperty("diagnostics").EnumerateArray().ShouldContain(item => item.GetProperty("id").GetString() == "native-report");
            attachedResultDoc.GetProperty("diagnostics").EnumerateArray().ShouldContain(item => item.GetProperty("id").GetString() == "native-report");
            fixture.Cleanups.ShouldBe(1);
        }
        finally
        {
            ExitCiContext(previous);
        }
    }

    /// <summary>When an attached profile fails in CI, both owner and attached reports are retained, later attached profiles are skipped, and the owner drains and cleans up.</summary>
    /// <returns>The attached failure assertions.</returns>
    [Fact]
    public async Task PlannedAttachedFailureRetainsBothReportsSkipsLaterAndCleansUpInCiAsync()
    {
        if (!OperatingSystem.IsLinux())
        {
            Assert.Skip("The fake dotnet launcher uses a POSIX shell script.");
        }

        using PlatformManifestTestWorkspace workspace = new();
        Dictionary<string, string?> previous = EnterCiContext();
        try
        {
            using Fixture fixture = await Fixture.CreateAsync(workspace, ci: true).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(workspace.Root, "fail-attached"), "1", TestContext.Current.CancellationToken).ConfigureAwait(true);
            (int exit, JsonElement output) = await fixture.InvokeAsync(
                ["test", "--manifest", fixture.Manifest, "--mode", "source", "--profile", "lifecycle-suite", "--attach-profile", "attached-lifecycle-suite", "--attach-profile", "second-attached-suite", "--output", "json"],
                TestContext.Current.CancellationToken).ConfigureAwait(true);

            exit.ShouldBe((int)ToolExitCode.ProductOrTest, output.GetRawText());
            output.GetProperty("outcome").GetProperty("exitCode").GetString().ShouldBe("ProductOrTest");
            JsonElement attachedResults = output.GetProperty("attachedResults");
            attachedResults.GetArrayLength().ShouldBe(1);
            attachedResults[0].GetProperty("profile").GetString().ShouldBe("attached-lifecycle-suite");
            attachedResults[0].GetProperty("outcome").GetProperty("exitCode").GetString().ShouldBe("ProductOrTest");
            string ownerResultPath = output.GetProperty("testResultPath").GetString().ShouldNotBeNull();
            string attachedResultPath = attachedResults[0].GetProperty("testResultPath").GetString().ShouldNotBeNull();
            string ownerRunId = output.GetProperty("runId").GetString().ShouldNotBeNull();
            JsonElement.Parse(await File.ReadAllTextAsync(ownerResultPath, TestContext.Current.CancellationToken).ConfigureAwait(true)).GetProperty("terminal").GetProperty("outcome").GetString().ShouldBe("passed");
            JsonElement.Parse(await File.ReadAllTextAsync(attachedResultPath, TestContext.Current.CancellationToken).ConfigureAwait(true)).GetProperty("terminal").GetProperty("outcome").GetString().ShouldBe("failed");
            JsonElement ownerSelectedTest = JsonElement.Parse(await File.ReadAllTextAsync(Path.Combine(fixture.Options.StateDirectory, "diagnostics", ownerRunId, "selected-test.json"), TestContext.Current.CancellationToken).ConfigureAwait(true));
            ownerSelectedTest.GetProperty("diagnosticRuleIds").EnumerateArray().Select(item => item.GetString()).ShouldNotContain("HXT001");
            ownerSelectedTest.GetProperty("laterDiagnosticRuleIds").EnumerateArray().Select(item => item.GetString()).ShouldNotContain("HXT001");
            (await File.ReadAllLinesAsync(fixture.InvocationsLog, TestContext.Current.CancellationToken).ConfigureAwait(true)).Length.ShouldBe(2);
            fixture.Cleanups.ShouldBe(1);
        }
        finally
        {
            ExitCiContext(previous);
        }
    }

    /// <summary>When the owner profile fails, planned attached profiles are never admitted or started and exact cleanup still completes.</summary>
    /// <returns>The owner fail-fast assertions.</returns>
    [Fact]
    public async Task PlannedAttachedSkippedWhenOwnerFailsAsync()
    {
        if (!OperatingSystem.IsLinux())
        {
            Assert.Skip("The fake dotnet launcher uses a POSIX shell script.");
        }

        using PlatformManifestTestWorkspace workspace = new();
        Dictionary<string, string?> previous = EnterCiContext();
        try
        {
            using Fixture fixture = await Fixture.CreateAsync(workspace, ci: true).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(workspace.Root, "fail-owner"), "1", TestContext.Current.CancellationToken).ConfigureAwait(true);
            (int exit, JsonElement output) = await fixture.InvokeAsync(
                ["test", "--manifest", fixture.Manifest, "--mode", "source", "--profile", "lifecycle-suite", "--attach-profile", "attached-lifecycle-suite", "--output", "json"],
                TestContext.Current.CancellationToken).ConfigureAwait(true);

            exit.ShouldBe((int)ToolExitCode.ProductOrTest, output.GetRawText());
            output.TryGetProperty("attachedResults", out _).ShouldBeFalse();
            (await File.ReadAllLinesAsync(fixture.InvocationsLog, TestContext.Current.CancellationToken).ConfigureAwait(true)).Length.ShouldBe(1);
            fixture.Cleanups.ShouldBe(1);
        }
        finally
        {
            ExitCiContext(previous);
        }
    }

    /// <summary>Cancellation mid-attached stops the attached child, withdraws in CI, cleans up the owner, and exits Cancelled.</summary>
    /// <returns>The mid-attached cancellation assertions.</returns>
    [Fact]
    public async Task PlannedAttachedCancellationDrainsAndCleansUpAsync()
    {
        if (!OperatingSystem.IsLinux())
        {
            Assert.Skip("The fake dotnet launcher uses a POSIX shell script.");
        }

        using PlatformManifestTestWorkspace workspace = new();
        Dictionary<string, string?> previous = EnterCiContext();
        try
        {
            using Fixture fixture = await Fixture.CreateAsync(workspace, ci: true).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(workspace.Root, "block-attached"), "1", TestContext.Current.CancellationToken).ConfigureAwait(true);
            using CancellationTokenSource cancellation = CancellationTokenSource.CreateLinkedTokenSource(TestContext.Current.CancellationToken);
            Task<(int Exit, JsonElement Output)> running = fixture.InvokeAsync(
                ["test", "--manifest", fixture.Manifest, "--mode", "source", "--profile", "lifecycle-suite", "--attach-profile", "attached-lifecycle-suite", "--output", "json"],
                cancellation.Token);
            string startedMarker = Path.Combine(workspace.Root, "attached-started");
            DateTimeOffset deadline = DateTimeOffset.UtcNow.AddSeconds(20);
            while (!File.Exists(startedMarker) && DateTimeOffset.UtcNow < deadline)
            {
                await Task.Delay(25, TestContext.Current.CancellationToken).ConfigureAwait(true);
            }

            File.Exists(startedMarker).ShouldBeTrue("The attached child did not start in time.");
            await cancellation.CancelAsync().ConfigureAwait(true);
            (int exit, JsonElement output) = await running.WaitAsync(TimeSpan.FromSeconds(30), TestContext.Current.CancellationToken).ConfigureAwait(true);

            exit.ShouldBe((int)ToolExitCode.Cancelled, output.GetRawText());
            output.GetProperty("outcome").GetProperty("exitCode").GetString().ShouldBe("Cancelled");
            output.GetProperty("diagnostics").EnumerateArray().Select(item => item.GetProperty("ruleId").GetString()).ShouldNotContain("HXT008");
            string ownerRunId = output.GetProperty("runId").GetString().ShouldNotBeNull();
            string ownerResultPath = output.GetProperty("testResultPath").GetString().ShouldNotBeNull();
            File.Exists(ownerResultPath).ShouldBeTrue();
            TestEnvironmentContractReader.ReadResult(ownerResultPath, TestContext.Current.CancellationToken).IsValid.ShouldBeTrue();
            JsonElement ownerResultDoc = JsonElement.Parse(await File.ReadAllTextAsync(ownerResultPath, TestContext.Current.CancellationToken).ConfigureAwait(true));
            ownerResultDoc.GetProperty("terminal").GetProperty("outcome").GetString().ShouldBe("cancelled");
            ownerResultDoc.GetProperty("terminal").GetProperty("cause").GetString().ShouldBe("run-cancelled");
            JsonElement ownerSelectedTest = JsonElement.Parse(await File.ReadAllTextAsync(Path.Combine(fixture.Options.StateDirectory, "diagnostics", ownerRunId, "selected-test.json"), TestContext.Current.CancellationToken).ConfigureAwait(true));
            ownerSelectedTest.GetProperty("diagnosticRuleIds").EnumerateArray().Select(item => item.GetString()).ShouldNotContain("HXT008");
            ownerSelectedTest.GetProperty("laterDiagnosticRuleIds").EnumerateArray().Select(item => item.GetString()).ShouldNotContain("HXR031");
            fixture.Cleanups.ShouldBe(1);
            fixture.OwnerStatusAtCleanup.ShouldBe(CompositionRunStatus.Cancelled);
            fixture.AttachmentsAtCleanup.ShouldNotBeEmpty();
            fixture.AttachmentsAtCleanup.ShouldAllBe(item => item.Termination != null && item.Termination.Failures.Count == 0);
        }
        finally
        {
            ExitCiContext(previous);
        }
    }

    /// <summary>An attached profile whose execution outlives its declared executionTimeoutSeconds is stopped at expiry and fails the run cleanly.</summary>
    /// <returns>The expiry assertions.</returns>
    [Fact]
    public async Task PlannedAttachedExpiryStopsChildAndFailsRunAsync()
    {
        if (!OperatingSystem.IsLinux())
        {
            Assert.Skip("The fake dotnet launcher uses a POSIX shell script.");
        }

        using PlatformManifestTestWorkspace workspace = new();
        Dictionary<string, string?> previous = EnterCiContext();
        try
        {
            using Fixture fixture = await Fixture.CreateAsync(workspace, ci: true, attachedTimeoutSeconds: 2).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(workspace.Root, "block-attached"), "1", TestContext.Current.CancellationToken).ConfigureAwait(true);
            (int exit, JsonElement output) = await fixture.InvokeAsync(
                ["test", "--manifest", fixture.Manifest, "--mode", "source", "--profile", "lifecycle-suite", "--attach-profile", "attached-lifecycle-suite", "--output", "json"],
                TestContext.Current.CancellationToken).ConfigureAwait(true);

            exit.ShouldBe((int)ToolExitCode.Cancelled, output.GetRawText());
            JsonElement attachedEntry = output.GetProperty("attachedResults")[0];
            attachedEntry.GetProperty("status").GetString().ShouldBe("withdrawn");
            attachedEntry.GetProperty("attachment").GetProperty("endReason").GetString().ShouldBe("expired");
            fixture.OwnerStatusAtCleanup.ShouldNotBe(CompositionRunStatus.Cancelled);
            fixture.Cleanups.ShouldBe(1);
        }
        finally
        {
            ExitCiContext(previous);
        }
    }

    /// <summary>When owner cleanup fails after an attached hold expiry, the failed cleanup status is preserved rather than masked as withdrawn.</summary>
    /// <returns>The cleanup-failure preservation assertions.</returns>
    [Fact]
    public async Task PlannedAttachedCleanupFailureAfterExpiryPreservesFailedStatusAsync()
    {
        if (!OperatingSystem.IsLinux())
        {
            Assert.Skip("The fake dotnet launcher uses a POSIX shell script.");
        }

        using PlatformManifestTestWorkspace workspace = new();
        Dictionary<string, string?> previous = EnterCiContext();
        try
        {
            using Fixture fixture = await Fixture.CreateAsync(workspace, ci: true, attachedTimeoutSeconds: 2, failCleanup: true).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(workspace.Root, "block-attached"), "1", TestContext.Current.CancellationToken).ConfigureAwait(true);
            (int exit, JsonElement output) = await fixture.InvokeAsync(
                ["test", "--manifest", fixture.Manifest, "--mode", "source", "--profile", "lifecycle-suite", "--attach-profile", "attached-lifecycle-suite", "--output", "json"],
                TestContext.Current.CancellationToken).ConfigureAwait(true);

            exit.ShouldBe((int)ToolExitCode.TopologyOrLifecycle, output.GetRawText());
            output.GetProperty("status").GetString().ShouldBe("failed");
            output.GetProperty("outcome").GetProperty("exitCode").GetString().ShouldBe("TopologyOrLifecycle");
            JsonElement attachedEntry = output.GetProperty("attachedResults")[0];
            attachedEntry.GetProperty("status").GetString().ShouldBe("withdrawn");
            attachedEntry.GetProperty("attachment").GetProperty("endReason").GetString().ShouldBe("expired");
            string[] ruleIds = [.. output.GetProperty("diagnostics").EnumerateArray().Select(item => item.GetProperty("ruleId").GetString() ?? string.Empty)];
            ruleIds.ShouldContain("HXR023");
            ruleIds.ShouldContain("HXI013");
            fixture.Cleanups.ShouldBe(1);
        }
        finally
        {
            ExitCiContext(previous);
        }
    }

    /// <summary>Human formatting keeps the owner's test-result field on the owner line and emits escaped attached-profile lines separately.</summary>
    /// <returns>The formatter assertions.</returns>
    [Fact]
    public async Task ToolDiagnosticFormatterHumanOutputKeepsOwnerTestResultSeparateFromAttachedLinesAsync()
    {
        ToolCommandResult result = new("passed", ToolOutcome.Passed(), [])
        {
            TestResultPath = "/tmp/owner/test-result.json",
            AttachedResults =
            [
                new AttachedProfileResult("attached-one", "completed", ToolOutcome.Passed(), [])
                {
                    RunId = new string('a', 32),
                    TestResultPath = "/tmp/attached-one/test-result.json",
                },
                new AttachedProfileResult("attached\ttwo", "failed", ToolOutcome.Passed().Fail(ToolPhase.Test, ToolFailureCategory.ProductOrTest, "HXT001", ToolExitCode.ProductOrTest), [])
                {
                    RunId = new string('b', 32),
                    TestResultPath = "/tmp/attached\ntwo/test-result.json",
                },
            ],
        };

        StringWriter writer = new();
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable lifetime = writer.ConfigureAwait(true);
        await ToolDiagnosticFormatter.WriteAsync(writer, result, ToolOutputFormat.Human, TestContext.Current.CancellationToken).ConfigureAwait(true);
        string[] lines = writer.ToString().TrimEnd('\r', '\n').Split('\n');
        lines.Length.ShouldBe(3);
        lines[0].ShouldBe("passed: Success test-result=/tmp/owner/test-result.json");
        lines[1].ShouldBe($"attached-profile=attached-one status=completed exit-code=Success run={new string('a', 32)} test-result=/tmp/attached-one/test-result.json");
        lines[2].ShouldBe($"attached-profile=attached\\ttwo status=failed exit-code=ProductOrTest run={new string('b', 32)} test-result=/tmp/attached\\ntwo/test-result.json");
    }

    /// <summary>Invalid --attach-profile combinations and tampered/missing prepared native build receipts refuse before owner startup.</summary>
    /// <returns>The refusal assertions.</returns>
    [Fact]
    public async Task PlannedAttachedCliAndPreparedRefusalsFailBeforeStartupAsync()
    {
        if (!OperatingSystem.IsLinux())
        {
            Assert.Skip("The fake dotnet launcher uses a POSIX shell script.");
        }

        using PlatformManifestTestWorkspace workspace = new();
        using Fixture fixture = await Fixture.CreateAsync(workspace, ci: true, packageMode: true, includeRefusalProfiles: true).ConfigureAwait(true);
        string evidenceFile = Path.Combine(workspace.Root, "refused-evidence.json");
        string candidateRequest = Path.Combine(workspace.Root, "candidate-request.json");
        await File.WriteAllTextAsync(candidateRequest, "{}", TestContext.Current.CancellationToken).ConfigureAwait(true);
        (string[] Args, ToolExitCode ExpectedExit, string ExpectedRule)[] cases =
        [
            (["test", "--manifest", fixture.Manifest, "--mode", "package", "--profile", "lifecycle-package", "--attach-profile", "attached-lifecycle-package", "--attach-to", new string('a', 32), "--output", "json"], ToolExitCode.UsageOrManifest, "HXC001"),
            (["test", "--manifest", fixture.Manifest, "--mode", "package", "--profile", "lifecycle-package", "--attach-profile", "lifecycle-package", "--output", "json"], ToolExitCode.UsageOrManifest, "HXC002"),
            (["test", "--manifest", fixture.Manifest, "--mode", "package", "--profile", "lifecycle-package", "--attach-profile", "attached-lifecycle-package", "--attach-profile", "attached-lifecycle-package", "--output", "json"], ToolExitCode.UsageOrManifest, "HXC002"),
            (["test", "--manifest", fixture.Manifest, "--mode", "package", "--profile", "lifecycle-package", "--attach-profile", "missing-profile", "--output", "json"], ToolExitCode.UsageOrManifest, "HXC002"),
            (["test", "--manifest", fixture.Manifest, "--mode", "package", "--profile", "lifecycle-package", "--attach-profile", "attached-lifecycle-package", "--with-owner", "eventstore", "--output", "json"], ToolExitCode.UsageOrManifest, "HXC002"),
            (["test", "--manifest", fixture.Manifest, "--mode", "package", "--profile", "lifecycle-package", "--attach-profile", "attached-lifecycle-package", "--evidence", evidenceFile, "--output", "json"], ToolExitCode.UsageOrManifest, "HXC002"),
            (["test", "--manifest", fixture.Manifest, "--mode", "package", "--profile", "lifecycle-package", "--attach-profile", "attached-lifecycle-package", "--candidate-request", candidateRequest, "--output", "json"], ToolExitCode.UsageOrManifest, "HXC002"),
            (["test", "--manifest", fixture.Manifest, "--mode", "package", "--profile", "lifecycle-package", "--attach-profile", "source-only-suite", "--output", "json"], ToolExitCode.UsageOrManifest, "HXC002"),
            (["test", "--manifest", fixture.Manifest, "--mode", "package", "--profile", "lifecycle-package", "--attach-profile", "gated-package", "--output", "json"], ToolExitCode.UsageOrManifest, "HXC002"),
            (["test", "--manifest", fixture.Manifest, "--mode", "package", "--profile", "gated-package", "--attach-profile", "attached-lifecycle-package", "--output", "json"], ToolExitCode.UsageOrManifest, "HXC002"),
        ];

        foreach ((string[] args, ToolExitCode expectedExit, string expectedRule) in cases)
        {
            (int exit, JsonElement output) = await fixture.InvokeAsync(args, TestContext.Current.CancellationToken).ConfigureAwait(true);
            exit.ShouldBe((int)expectedExit, output.GetRawText());
            output.GetProperty("diagnostics").EnumerateArray().ShouldContain(item => item.GetProperty("ruleId").GetString() == expectedRule);
            fixture.Starts.ShouldBe(0);
        }

        File.Exists(evidenceFile).ShouldBeFalse();

        // Tampered prepared native build handoff must refuse with HXW013 before any owner startup.
        string fakeReceipt = Path.Combine(workspace.Root, "tampered-receipt.json");
        await File.WriteAllTextAsync(fakeReceipt, "{}", TestContext.Current.CancellationToken).ConfigureAwait(true);
        (int handoffExit, JsonElement handoffOutput) = await fixture.InvokeAsync(
            ["test", "--manifest", fixture.Manifest, "--mode", "package", "--profile", "lifecycle-package", "--attach-profile", "attached-lifecycle-package", "--prepared-native-build", fakeReceipt, "--prepared-native-build-sha256", new string('0', 64), "--output", "json"],
            TestContext.Current.CancellationToken).ConfigureAwait(true);
        handoffExit.ShouldBe((int)ToolExitCode.PrerequisiteUnavailable, handoffOutput.GetRawText());
        handoffOutput.GetProperty("diagnostics").EnumerateArray().ShouldContain(item => item.GetProperty("ruleId").GetString() == "HXW013");
        fixture.Starts.ShouldBe(0);
    }

    /// <summary>A valid digest-matching receipt.json that seals only the owner profile refuses --attach-profile with HXW013 before startup.</summary>
    /// <returns>The pre-startup valid-receipt omission assertions.</returns>
    [Fact]
    public async Task PlannedAttachedMissingFromValidPreparedReceiptRefusesBeforeStartupAsync()
    {
        CancellationToken token = TestContext.Current.CancellationToken;
        using PlatformManifestTestWorkspace template = new();
        string root = Path.Combine(Path.GetTempPath(), "hexalith-planned-receipt-" + Guid.NewGuid().ToString("N"));
        _ = Directory.CreateDirectory(root);
        try
        {
            string moduleRoot = Path.GetFullPath(template.Root);
            string buildsRoot = Path.Combine(moduleRoot, "references", "Hexalith.Builds");
            string platformRoot = Path.Combine(root, "platform");
            _ = Directory.CreateDirectory(buildsRoot);
            _ = Directory.CreateDirectory(Path.Combine(platformRoot, "src", "Hexalith.Platform.Composition"));

            await File.WriteAllTextAsync(Path.Combine(moduleRoot, ".gitignore"), "references/\n", token).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(moduleRoot, "Lifecycle.Tests.csproj"), "<Project />", token).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(moduleRoot, "Attached.Tests.csproj"), "<Project />", token).ConfigureAwait(true);
            template.Document["modules"]![0]!["tests"] = JsonNode.Parse("""
                [
                  {"name":"lifecycle-package","executor":"mtp","entry":"Lifecycle.Tests.csproj","reportFormat":"trx","executionTimeoutSeconds":60,"stopTimeoutSeconds":30,"mode":"package"},
                  {"name":"attached-lifecycle-package","executor":"mtp","entry":"Attached.Tests.csproj","reportFormat":"trx","executionTimeoutSeconds":60,"stopTimeoutSeconds":30,"mode":"package"}
                ]
                """);
            string manifestPath = template.Save();
            string modelProject = Path.Combine(platformRoot, "src", "Hexalith.Platform.Composition", "Hexalith.Platform.Composition.csproj");
            await File.WriteAllTextAsync(modelProject, "<Project />", token).ConfigureAwait(true);
            await File.WriteAllTextAsync(Path.Combine(buildsRoot, "README.md"), "# builds\n", token).ConfigureAwait(true);

            _ = await InitGitRepoAsync(moduleRoot, token).ConfigureAwait(true);
            string buildsCommit = await InitGitRepoAsync(buildsRoot, token).ConfigureAwait(true);
            string platformCommit = await InitGitRepoAsync(platformRoot, token).ConfigureAwait(true);

            PlatformIdentity identity = new(
                platformCommit,
                platformCommit,
                platformCommit,
                platformRoot,
                "v1.0.0",
                buildsCommit,
                "1.0.0",
                Path.Combine(moduleRoot, ".platform"),
                false);
            SourceMapping mapping = new(
                WorkspaceMode.Package,
                moduleRoot,
                "sample",
                [
                    new("sample", "source", moduleRoot),
                    new("Hexalith.Builds", "source", buildsRoot),
                    new("Hexalith.Platform", "source", platformRoot),
                ],
                true)
            {
                PlatformIdentity = identity,
            };

            IReadOnlyDictionary<string, string> source = await NativeBuildSource.CaptureAsync(mapping, manifestPath, token).ConfigureAwait(true);
            IReadOnlyList<PlatformModuleDeclaration> declarations = PlatformManifestValidator.Validate([manifestPath], token).Declarations!;
            ModuleTestSelection ownerSelection = ModuleTestSelection.Select(declarations, "lifecycle-package", manifestPath, DateTimeOffset.UtcNow).ShouldNotBeNull();
            string dummyHash = new('a', 64);
            Dictionary<string, string> modelFiles = new(StringComparer.Ordinal)
            {
                ["Hexalith.Platform.Composition.dll"] = dummyHash,
                ["Hexalith.Platform.Composition.deps.json"] = dummyHash,
                ["Hexalith.Platform.Composition.runtimeconfig.json"] = dummyHash,
                ["restore-evidence.json"] = dummyHash,
            };
            Dictionary<string, string> ownerFiles = new(StringComparer.Ordinal)
            {
                ["Lifecycle.Tests.dll"] = dummyHash,
                ["Lifecycle.Tests.deps.json"] = dummyHash,
                ["Lifecycle.Tests.runtimeconfig.json"] = dummyHash,
                ["restore-evidence.json"] = dummyHash,
            };
            Dictionary<string, NativeBuildComponent> components = new(StringComparer.Ordinal)
            {
                [PreparedNativeBuild.ModelRole] = new NativeBuildComponent(
                    PreparedNativeBuild.ModelRole,
                    "Hexalith.Platform.Composition.dll",
                    modelProject,
                    NativeBuildInventory.HashFile(modelProject, token),
                    "net11.0",
                    string.Empty,
                    dummyHash,
                    new Dictionary<string, NativeBuildPackageIdentity>(StringComparer.Ordinal),
                    modelFiles),
                [PreparedNativeBuild.TestRole(ownerSelection.Name)] = new NativeBuildComponent(
                    PreparedNativeBuild.TestRole(ownerSelection.Name),
                    "Lifecycle.Tests.dll",
                    Path.GetFullPath(Path.Combine(moduleRoot, ownerSelection.Entry)),
                    ownerSelection.EntryHash,
                    "net11.0",
                    string.Empty,
                    dummyHash,
                    new Dictionary<string, NativeBuildPackageIdentity>(StringComparer.Ordinal),
                    ownerFiles),
                [PreparedNativeBuild.CompositionRole(ownerSelection.Name, "sample")] = new NativeBuildComponent(
                    PreparedNativeBuild.CompositionRole(ownerSelection.Name, "sample"),
                    "Sample.dll",
                    Path.GetFullPath(Path.Combine(moduleRoot, ownerSelection.Entry)),
                    ownerSelection.EntryHash,
                    "net11.0",
                    string.Empty,
                    dummyHash,
                    new Dictionary<string, NativeBuildPackageIdentity>(StringComparer.Ordinal),
                    new Dictionary<string, string>(StringComparer.Ordinal)
                    {
                        ["Sample.dll"] = dummyHash,
                        ["Sample.deps.json"] = dummyHash,
                        ["Sample.runtimeconfig.json"] = dummyHash,
                        ["restore-evidence.json"] = dummyHash,
                    }),
            };
            NativeBuildReceipt receipt = new(
                "hexalith.native-build.v1",
                "Release",
                source,
                new Dictionary<string, string>(StringComparer.Ordinal)
                {
                    [ownerSelection.Name] = PreparedNativeBuild.ProfileIdentity(ownerSelection),
                },
                components);
            string receiptDir = Path.Combine(root, "prepared");
            _ = Directory.CreateDirectory(receiptDir);
            string receiptPath = Path.Combine(receiptDir, "receipt.json");
            byte[] receiptBytes = JsonSerializer.SerializeToUtf8Bytes(receipt, _camelCaseJson);
            await File.WriteAllBytesAsync(receiptPath, receiptBytes, token).ConfigureAwait(true);
            string receiptSha256 = NativeBuildInventory.Hash(receiptBytes);

            int starts = 0;
            CompositionEngineOptions options = LocalRunLifecycleFixture.Options(root, ownerSelection) with
            {
                SelectedTest = null,
                SourceMapping = mapping,
                ContinuousIntegrationOverride = true,
                RootManifestCheckOverride = (_, _) => Task.FromResult(true),
                SelectedPlatformStartOverride = (_, _, _) =>
                {
                    starts++;
                    throw new InvalidOperationException("Owner must not start when an attached profile is missing from receipt.json.");
                },
            };

            StringWriter outputWriter = new();
            await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable lifetime = outputWriter.ConfigureAwait(true);
            int exit = await ModuleCommandApplication.InvokeAsync(
                ["test", "--manifest", manifestPath, "--mode", "package", "--profile", "lifecycle-package", "--attach-profile", "attached-lifecycle-package", "--prepared-native-build", receiptPath, "--prepared-native-build-sha256", receiptSha256, "--output", "json"],
                outputWriter,
                TextWriter.Null,
                token,
                "child.dll",
                options).ConfigureAwait(true);
            JsonElement output = JsonElement.Parse(outputWriter.ToString());
            exit.ShouldBe((int)ToolExitCode.PrerequisiteUnavailable, output.GetRawText());
            output.GetProperty("diagnostics").EnumerateArray().ShouldContain(item =>
                item.GetProperty("ruleId").GetString() == "HXW013"
                && (item.GetProperty("message").GetString() ?? string.Empty).Contains("selected profile, executor, project or composition closure differs", StringComparison.Ordinal));
            starts.ShouldBe(0);
        }
        finally
        {
            Directory.Delete(root, true);
        }
    }

    /// <summary>Defense in depth: if PreparedNativeBuild omits an attached profile, the supervisor refuses it without fallback compilation.</summary>
    /// <returns>The no-fallback-compile assertions.</returns>
    [Fact]
    public async Task PlannedAttachedOmittedFromPreparedInventoryRefusesWithoutFallbackCompileAsync()
    {
        if (!OperatingSystem.IsLinux())
        {
            Assert.Skip("The fake dotnet launcher uses a POSIX shell script.");
        }

        using PlatformManifestTestWorkspace workspace = new();
        Dictionary<string, string?> previous = EnterCiContext();
        try
        {
            using Fixture fixture = await Fixture.CreateAsync(workspace, ci: true, omitAttachedFromPrepared: true).ConfigureAwait(true);
            (int exit, JsonElement output) = await fixture.InvokeAsync(
                ["test", "--manifest", fixture.Manifest, "--mode", "source", "--profile", "lifecycle-suite", "--attach-profile", "attached-lifecycle-suite", "--output", "json"],
                TestContext.Current.CancellationToken).ConfigureAwait(true);

            exit.ShouldNotBe(0, output.GetRawText());
            JsonElement attachedEntry = output.GetProperty("attachedResults")[0];
            attachedEntry.GetProperty("outcome").GetProperty("exitCode").GetString().ShouldNotBe("Success");
            string[] invocations = await File.ReadAllLinesAsync(fixture.InvocationsLog, TestContext.Current.CancellationToken).ConfigureAwait(true);
            invocations.Length.ShouldBe(1);
            invocations[0].ShouldContain("/Lifecycle.Tests.dll");
            fixture.Cleanups.ShouldBe(1);
        }
        finally
        {
            ExitCiContext(previous);
        }
    }

    private static async Task<string> InitGitRepoAsync(string directory, CancellationToken token)
    {
        foreach (string[] args in new string[][]
        {
            ["init", "-q"],
            ["config", "user.email", "tests@example.invalid"],
            ["config", "user.name", "Tests"],
            ["add", "-A"],
            ["commit", "-q", "-m", "init"],
        })
        {
            CompositionProcessResult step = await GitWorkspaceProcess.RunAsync(directory, token, args).ConfigureAwait(false);
            step.ExitCode.ShouldBe(0, step.Output);
        }

        CompositionProcessResult head = await GitWorkspaceProcess.RunAsync(directory, token, "rev-parse", "HEAD").ConfigureAwait(false);
        head.ExitCode.ShouldBe(0, head.Output);
        return head.Output.Trim();
    }

    private static Dictionary<string, string?> EnterCiContext()
    {
        Dictionary<string, string> values = new(StringComparer.Ordinal)
        {
            ["CI"] = "true",
            ["GITHUB_ACTIONS"] = "true",
            ["GITHUB_REPOSITORY"] = "o/r",
            ["GITHUB_RUN_ID"] = "101",
            ["GITHUB_RUN_ATTEMPT"] = "2",
            ["GITHUB_JOB"] = "ci",
            ["RUNNER_ENVIRONMENT"] = "github-hosted",
            ["RUNNER_OS"] = "Linux",
        };
        Dictionary<string, string?> previous = values.Keys.ToDictionary(name => name, Environment.GetEnvironmentVariable, StringComparer.Ordinal);
        foreach ((string name, string value) in values)
        {
            Environment.SetEnvironmentVariable(name, value);
        }

        return previous;
    }

    private static Dictionary<string, string?> EnterLocalContext()
    {
        string[] names =
        [
            "CI",
            "GITHUB_ACTIONS",
            "GITHUB_REPOSITORY",
            "GITHUB_RUN_ID",
            "GITHUB_RUN_ATTEMPT",
            "GITHUB_JOB",
            "RUNNER_ENVIRONMENT",
            "RUNNER_OS",
        ];
        Dictionary<string, string?> previous = names.ToDictionary(name => name, Environment.GetEnvironmentVariable, StringComparer.Ordinal);
        foreach (string name in names)
        {
            Environment.SetEnvironmentVariable(name, null);
        }

        return previous;
    }

    private static void ExitCiContext(Dictionary<string, string?>? previous)
    {
        foreach ((string name, string? value) in previous ?? [])
        {
            Environment.SetEnvironmentVariable(name, value);
        }
    }

    private sealed class Fixture : IDisposable
    {
        private readonly Process _host = new();

        public string Manifest { get; private set; } = string.Empty;

        public string InvocationsLog { get; private set; } = string.Empty;

        public CompositionEngineOptions Options { get; private set; } = null!;

        public int Starts { get; private set; }

        public int Cleanups { get; private set; }

        public IReadOnlyList<CompositionAttachment> AttachmentsAtCleanup { get; private set; } = [];

        public CompositionRunStatus? OwnerStatusAtCleanup { get; private set; }

        public static async Task<Fixture> CreateAsync(PlatformManifestTestWorkspace workspace, bool ci, bool withCredentials = false, int attachedTimeoutSeconds = 60, bool packageMode = false, bool omitAttachedFromPrepared = false, bool failCleanup = false, bool includeRefusalProfiles = false)
        {
            Fixture fixture = new();
            CancellationToken token = TestContext.Current.CancellationToken;
            foreach (string project in new[] { "Lifecycle.Tests.csproj", "Attached.Tests.csproj", "SecondAttached.Tests.csproj" })
            {
                await File.WriteAllTextAsync(Path.Combine(workspace.Root, project), "<Project />", token).ConfigureAwait(false);
            }

            string modeName = packageMode ? "package" : "source";
            string suffix = packageMode ? "package" : "suite";
            string extraProfiles = includeRefusalProfiles
                ? """
                  ,
                  {"name":"source-only-suite","executor":"mtp","entry":"Attached.Tests.csproj","reportFormat":"trx","executionTimeoutSeconds":60,"stopTimeoutSeconds":30,"mode":"source"},
                  {"name":"gated-package","executor":"mtp","entry":"SecondAttached.Tests.csproj","reportFormat":"trx","executionTimeoutSeconds":60,"stopTimeoutSeconds":30,"mode":"package","daprRuntimeVersion":"1.19.2"}
                  """
                : string.Empty;
            workspace.Document["modules"]![0]!["tests"] = JsonNode.Parse($$"""
                [
                  {"name":"lifecycle-{{suffix}}","executor":"mtp","entry":"Lifecycle.Tests.csproj","reportFormat":"trx","executionTimeoutSeconds":60,"stopTimeoutSeconds":30,"mode":"{{modeName}}"},
                  {"name":"attached-lifecycle-{{suffix}}","executor":"mtp","entry":"Attached.Tests.csproj","reportFormat":"trx","executionTimeoutSeconds":{{attachedTimeoutSeconds}},"stopTimeoutSeconds":30,"mode":"{{modeName}}"},
                  {"name":"second-attached-{{suffix}}","executor":"mtp","entry":"SecondAttached.Tests.csproj","reportFormat":"trx","executionTimeoutSeconds":60,"stopTimeoutSeconds":30,"mode":"{{modeName}}"}{{extraProfiles}}
                ]
                """);
            fixture.Manifest = workspace.Save();
            fixture.InvocationsLog = Path.Combine(workspace.Root, "dotnet-invocations.log");

            string dotnetDouble = Path.Combine(workspace.Root, "fake-dotnet");
            string pythonScript = dotnetDouble + ".py";
            const string script = """
                import base64, json, os, pathlib, shutil, sys, time
                root = pathlib.Path(__file__).parent
                with open(root / 'dotnet-invocations.log', 'a', encoding='utf-8') as stream:
                    stream.write(' '.join(sys.argv[1:]) + '\n')
                assembly = sys.argv[1]
                run = os.environ['HEXALITH_G4_RUN_ID']
                token = os.environ['HEXALITH_G4_ACCESS_TOKEN'].split('.')[1]
                claims = json.loads(base64.urlsafe_b64decode(token + '=' * (-len(token) % 4)))
                credentials = os.environ.get('HEXALITH_TEST_ENDPOINT_CREDENTIALS_PATH')
                bound = json.loads(pathlib.Path(credentials).read_text())['runId'] if credentials else None
                shutil.copy(os.environ['HEXALITH_TEST_ENVIRONMENT_PATH'], root / ('descriptor-' + run + '.json'))
                (root / ('observed-' + run + '.json')).write_text(json.dumps({
                    'assembly': assembly,
                    'exp': claims['exp'],
                    'jti': claims.get('jti'),
                    'credentialsRunId': bound,
                }))
                is_attached = 'Attached.Tests.dll' in assembly
                if is_attached:
                    (root / 'attached-started').write_text(str(os.getpid()))
                    if (root / 'block-attached').exists():
                        while True:
                            time.sleep(0.05)
                should_fail = (is_attached and (root / 'fail-attached').exists()) or ((not is_attached) and (root / 'fail-owner').exists())
                outcome = 'Failed' if should_fail else 'Completed'
                passed = 0 if should_fail else 2
                failed = 1 if should_fail else 0
                total = passed + failed
                rows = '<UnitTestResult testId="t1" outcome="Failed" />' if should_fail else '<UnitTestResult testId="t1" outcome="Passed" /><UnitTestResult testId="t2" outcome="Passed" />'
                trx = f'<TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010"><Results>{rows}</Results><ResultSummary outcome="{outcome}"><Counters total="{total}" executed="{total}" passed="{passed}" failed="{failed}" /></ResultSummary></TestRun>'
                pathlib.Path(os.environ['HEXALITH_G4_TEST_REPORT_PATH']).write_text(trx, encoding='utf-8')
                raise SystemExit(1 if should_fail else 0)
                """;
            await File.WriteAllTextAsync(pythonScript, script.ReplaceLineEndings("\n"), token).ConfigureAwait(false);
            CompositionTestFiles.WriteScript(dotnetDouble, $"exec python3 \"{pythonScript}\" \"$@\"\n");

            IReadOnlyList<PlatformModuleDeclaration> declarations = PlatformManifestValidator.Validate([fixture.Manifest], token).Declarations!;
            ModuleTestSelection ownerSelection = ModuleTestSelection.Select(declarations, "lifecycle-" + suffix, fixture.Manifest, DateTimeOffset.UtcNow).ShouldNotBeNull();
            ModuleTestSelection attachedSelection = ModuleTestSelection.Select(declarations, "attached-lifecycle-" + suffix, fixture.Manifest, DateTimeOffset.UtcNow).ShouldNotBeNull();
            ModuleTestSelection secondAttachedSelection = ModuleTestSelection.Select(declarations, "second-attached-" + suffix, fixture.Manifest, DateTimeOffset.UtcNow).ShouldNotBeNull();

            JsonElement context = ci
                ? JsonSerializer.SerializeToElement(new { kind = "ci", repository = "o/r", workflowRunId = "101", workflowAttempt = 2, jobId = "ci", runnerKind = "github-hosted", operatingSystem = "Linux", disposable = true })
                : JsonSerializer.SerializeToElement(new { kind = "local" });

            fixture.Options = LocalRunLifecycleFixture.Options(workspace.Root, ownerSelection) with
            {
                SelectedTest = null,
                WorkspaceRoot = Path.Combine(workspace.Root, "workspace"),
                SourceMapping = new SourceMapping(packageMode ? WorkspaceMode.Package : WorkspaceMode.Source, workspace.Root, "sample", [new("sample", "source", workspace.Root)], false),
                ContinuousIntegrationOverride = ci,
                NativeDotnetCommand = dotnetDouble,
                HoldPollInterval = TimeSpan.FromMilliseconds(25),
                AttachedPickupTimeout = TimeSpan.FromSeconds(15),
                SelectedPlatformStartOverride = async (_, selection, startToken) =>
                {
                    fixture.Starts++;
                    ExecutingToolIdentity executor = ExecutingToolIdentity.Capture();
                    CompositionRunPlan plan = await TestEnvironmentProvisioningFixture.PrepareAsync(
                        CompositionTestFiles.CreatePlan(workspace.Root, CompositionRunPlanFactory.NewRunId()) with { SelectedTest = selection, ExecutingTool = executor },
                        fixture.Manifest,
                        workspace.Root).ConfigureAwait(false);
                    Func<CompositionDeclarationOptions, CompositionDeclarationOptions>? declarationOverride = null;
                    if (packageMode)
                    {
                        (plan, declarationOverride) = await ConvertPlanToPackageModeAsync(plan, workspace.Root, startToken).ConfigureAwait(false);
                    }

                    ModuleTestSelection[] seeded = omitAttachedFromPrepared ? [ownerSelection] : [ownerSelection, attachedSelection, secondAttachedSelection];
                    PreparedNativeBuild prepared = await SeedPreparedComponentsAsync(plan.Workspace, workspace.Root, seeded, startToken).ConfigureAwait(false);
                    plan = plan with { PreparedNativeBuild = prepared };
                    CompositionReadiness ready = TestEnvironmentProvisioningFixture.Observe(
                        new CompositionReadiness(CompositionReadiness.SupportedSchema, plan.RunId, new Uri("http://127.0.0.1:20012/"), null, [new("owned", "process", "Healthy")]),
                        "sample");
                    if (withCredentials)
                    {
                        ready = await SeedCredentialsAsync(plan, ready, startToken).ConfigureAwait(false);
                    }

                    CompositionRunSession session = new(plan, ready, "private-planned-attached-signing-key", fixture._host)
                    {
                        DeclarationOptionsOverride = declarationOverride,
                    };
                    await CompositionDocumentStore.WriteAsync(plan.ReadinessPath, ready, startToken).ConfigureAwait(false);
                    CompositionRunState issued = CompositionRunPlanFactory.CreateInitialState(plan.RunId, plan.Workspace, selection.ManifestHash, selection.RequestedAtUtc) with
                    {
                        ExecutingTool = executor,
                        StartupDurationSeconds = ready.StartupDurationSeconds,
                        StartupObservedAtUtc = ready.ObservedAt,
                        StartupDeadlineUtc = plan.StartupDeadlineUtc,
                        EffectiveDeadlineSeconds = plan.EffectiveDeadline?.TimeoutSeconds,
                        EffectiveDeadlineIsOverride = plan.EffectiveDeadline?.IsOverride ?? false,
                        EffectiveDeadlineJustification = plan.EffectiveDeadline?.Justification,
                        EnvironmentWorkIssued = true,
                        AttemptId = plan.AttemptId,
                        EnvironmentId = plan.EnvironmentId,
                        SelectedTest = selection,
                        Status = CompositionRunStatus.Ready,
                        ReadinessResults = [.. ready.Resources],
                        RetainOnFailure = !ci,
                        ExecutionContext = context,
                    };
                    await new CompositionRunStateStore(fixture.Options.StateDirectory).WriteAsync(issued, startToken).ConfigureAwait(false);
                    return new CompositionStartResult(new ToolCommandResult("ready", ToolOutcome.Passed(), []), plan.RunId, session);
                },
                PlatformDownOverride = async (session, _) =>
                {
                    fixture.Cleanups++;
                    string diagnostics = Path.Combine(fixture.Options.StateDirectory, "diagnostics", session.RunId);
                    fixture.AttachmentsAtCleanup = await CompositionAttachmentStore.ReadAsync(diagnostics, session.RunId, CancellationToken.None).ConfigureAwait(false);
                    fixture.OwnerStatusAtCleanup = (await new CompositionRunStateStore(fixture.Options.StateDirectory).TryReadAsync(session.RunId, CancellationToken.None).ConfigureAwait(false))?.Status;
                    Directory.Delete(session.Plan.Workspace, true);
                    if (failCleanup)
                    {
                        ToolDiagnostic failed = new("HXR023", ToolPhase.Cleanup, ToolFailureCategory.TopologyOrLifecycle, "Simulated owned cleanup failure.", "down");
                        return new CompositionDownResult(
                            new ToolCommandResult("failed", ToolOutcome.Passed().Fail(failed.Phase, failed.Category, failed.RuleId, ToolExitCode.TopologyOrLifecycle), [failed]),
                            new CompositionRunResources(["leftover-container"], []));
                    }

                    return new CompositionDownResult(new ToolCommandResult("completed", ToolOutcome.Passed(), []), new CompositionRunResources([], []));
                },
            };
            return fixture;
        }

        public void Dispose() => _host.Dispose();

        public async Task<(int Exit, JsonElement Output)> InvokeAsync(string[] arguments, CancellationToken cancellationToken)
        {
            StringWriter output = new();
            await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable lifetime = output.ConfigureAwait(false);
            int exit = await ModuleCommandApplication.InvokeAsync(arguments, output, TextWriter.Null, cancellationToken, "child.dll", Options).ConfigureAwait(false);
            using JsonDocument document = JsonDocument.Parse(output.ToString());
            return (exit, document.RootElement.Clone());
        }

        private static async Task<(CompositionRunPlan Plan, Func<CompositionDeclarationOptions, CompositionDeclarationOptions> Override)> ConvertPlanToPackageModeAsync(CompositionRunPlan plan, string root, CancellationToken token)
        {
            SourceMapping source = plan.SourceMapping!;
            string declarationsDirectory = Path.Combine(root, "src", "Hexalith.Platform.Composition", "Declarations");
            _ = Directory.CreateDirectory(declarationsDirectory);
            JsonObject provenance = [];
            Dictionary<string, string> commits = [with(StringComparer.Ordinal)];
            Dictionary<string, string> hashes = [with(StringComparer.Ordinal)];
            foreach (string owner in new[] { "eventstore", "tenants", "memories" })
            {
                string repository = CompositionDeclarationClosure.Repository(owner);
                string declaration = Path.Combine(source.Entries.Single(entry => entry.Identity == repository).Path!, "module", "hexalith.module-manifest.v2.json");
                byte[] bytes = await File.ReadAllBytesAsync(declaration, token).ConfigureAwait(false);
                await File.WriteAllBytesAsync(Path.Combine(declarationsDirectory, owner + ".json"), bytes, token).ConfigureAwait(false);
                string hash = Convert.ToHexStringLower(SHA256.HashData(bytes));
                commits[owner + "/1.0.0"] = new string('a', 40);
                hashes[owner + "/1.0.0"] = hash;
                provenance[owner] = new JsonObject
                {
                    ["repository"] = repository,
                    ["commit"] = new string('a', 40),
                    ["version"] = "1.0.0",
                    ["source"] = "module/hexalith.module-manifest.v2.json",
                    ["sha256"] = hash,
                };
            }

            await File.WriteAllTextAsync(Path.Combine(declarationsDirectory, "provenance.json"), provenance.ToJsonString(), token).ConfigureAwait(false);
            SourceMapping packageMapping = source with { Mode = WorkspaceMode.Package };
            string directory = Path.Combine(plan.Workspace, "source-mapping");
            string catalogFile = Path.Combine(directory, "pinned-tree", "Props", "Directory.Packages.props");
            await File.WriteAllTextAsync(
                catalogFile,
                "<Project><PropertyGroup><HexalithEventStoreVersion>1.0.0</HexalithEventStoreVersion><HexalithTenantsVersion>1.0.0</HexalithTenantsVersion><HexalithMemoriesVersion>1.0.0</HexalithMemoriesVersion></PropertyGroup></Project>",
                token).ConfigureAwait(false);
            string catalogHash = Convert.ToHexStringLower(SHA256.HashData(await File.ReadAllBytesAsync(catalogFile, token).ConfigureAwait(false)));
            Dictionary<string, string> files = new(StringComparer.Ordinal) { ["Props/Directory.Packages.props"] = catalogHash };
            Dictionary<string, string> versions = new(StringComparer.Ordinal)
            {
                ["Hexalith.EventStore.Aspire"] = "1.0.0",
                ["Hexalith.Tenants.Server"] = "1.0.0",
                ["Hexalith.Memories.Aspire"] = "1.0.0",
            };
            Dictionary<string, IReadOnlyDictionary<string, string>> projects = [with(StringComparer.Ordinal)];
            CatalogVersionSnapshot snapshot = new(packageMapping.ContentHash, packageMapping.PlatformIdentity!.CatalogCommit!, catalogHash, files, versions, projects, CatalogVersionSnapshot.ComputeHash(packageMapping.ContentHash, packageMapping.PlatformIdentity.CatalogCommit!, catalogHash, files, versions, projects));
            await File.WriteAllTextAsync(Path.Combine(directory, "catalog-versions.json"), JsonSerializer.Serialize(snapshot), token).ConfigureAwait(false);
            string mappingFile = Path.Combine(directory, "mapping.json");
            await File.WriteAllTextAsync(mappingFile, JsonSerializer.Serialize(packageMapping), token).ConfigureAwait(false);
            if (!OperatingSystem.IsWindows())
            {
                File.SetUnixFileMode(mappingFile, UnixFileMode.UserRead | UnixFileMode.UserWrite);
            }

            CompositionDeclarationOptions OverrideOptions(CompositionDeclarationOptions options) => options with
            {
                ConsumerProjectName = null,
                ReleaseCommits = commits,
                ReleaseSnapshotHashes = hashes,
            };

            IReadOnlyList<PlatformModuleDeclaration> closure = await CompositionDeclarationClosure.LoadForConsumerAsync(
                OverrideOptions(new CompositionDeclarationOptions(packageMapping, plan.PlatformDeclarationPaths)
                {
                    ActiveModule = plan.PlatformActiveModule,
                    Workspace = plan.Workspace,
                }),
                token).ConfigureAwait(false);
            CompositionRunPlan updated = plan with
            {
                SourceMapping = packageMapping,
                CompositionContentIdentity = TestEnvironmentDescriptorWriter.CompositionIdentity(closure, plan.SelectedTest),
            };
            return (updated, OverrideOptions);
        }

        private static async Task<PreparedNativeBuild> SeedPreparedComponentsAsync(string runWorkspace, string repoRoot, IReadOnlyList<ModuleTestSelection> selections, CancellationToken token)
        {
            Dictionary<string, NativeBuildComponent> components = [with(StringComparer.Ordinal)];
            Dictionary<string, string> profiles = [with(StringComparer.Ordinal)];
            foreach (ModuleTestSelection selection in selections)
            {
                string role = PreparedNativeBuild.TestRole(selection.Name);
                string directory = PreparedNativeBuild.DirectoryFor(runWorkspace, role);
                CompositionWorkspace.CreatePrivateDirectory(directory);
                string dllName = Path.ChangeExtension(Path.GetFileName(selection.Entry), ".dll");
                await File.WriteAllTextAsync(Path.Combine(directory, dllName), "prepared-" + selection.Name, token).ConfigureAwait(false);
                IReadOnlyDictionary<string, string> files = NativeBuildInventory.VerifyDirectory(directory, null, null, token);
                components[role] = new NativeBuildComponent(role, dllName, Path.Combine(repoRoot, selection.Entry), selection.EntryHash, "net11.0", string.Empty, new string('a', 64), new Dictionary<string, NativeBuildPackageIdentity>(), files);
                profiles[selection.Name] = PreparedNativeBuild.ProfileIdentity(selection);
            }

            return new PreparedNativeBuild(new string('a', 64), components, profiles);
        }

        private static async Task<CompositionReadiness> SeedCredentialsAsync(CompositionRunPlan plan, CompositionReadiness ready, CancellationToken token)
        {
            Uri invocation = new("http://127.0.0.1:20013/v1.0/invoke/sample/method/api/v1/");
            CompositionNativeHttpEndpoint endpoint = new("owned", "sample", "dapr-invocation", invocation, "owned-dapr-cli");
            CompositionResourceReadiness sidecar = new("owned-dapr-cli", "executable", "Healthy") { ModuleId = "sample", ObservedAt = DateTimeOffset.UtcNow, Endpoints = [new("http", "http", new Uri("http://127.0.0.1:20013/"))] };
            string path = Path.Combine(Path.GetFullPath(plan.Workspace), NativeTestHandoff.EndpointCredentialsFileName);
            JsonObject channel = new()
            {
                ["schema"] = NativeTestHandoff.EndpointCredentialsSchema,
                ["runId"] = plan.RunId,
                ["syntheticTenantId"] = plan.TenantNamespace,
                ["dataIsolationId"] = plan.ResourceNamespace,
                ["endpoints"] = new JsonArray(new JsonObject
                {
                    ["resourceId"] = "owned",
                    ["moduleId"] = "sample",
                    ["endpointName"] = "dapr-invocation",
                    ["uri"] = invocation.AbsoluteUri,
                    ["headerName"] = "dapr-api-token",
                    ["value"] = "fixture-planned-attached-credential",
                }),
            };
            CompositionWorkspace.CreatePrivateDirectory(plan.Workspace);
            await File.WriteAllTextAsync(path, channel.ToJsonString(), token).ConfigureAwait(false);
            if (!OperatingSystem.IsWindows())
            {
                File.SetUnixFileMode(path, UnixFileMode.UserRead | UnixFileMode.UserWrite);
            }

            return ready with
            {
                Resources = CompositionNativeHttpEndpoints.Bind([.. ready.Resources, sidecar], [endpoint]),
                NativeHttpEndpoints = [endpoint],
                NativeEndpointCredentialsPath = path,
            };
        }
    }
}
