// <copyright file="StartupReadinessTests.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.ModuleTool.Tests;

using System.Diagnostics;
using System.Globalization;
using System.Net;
using System.Net.Sockets;
using System.Text.Json;

using Hexalith.Builds.ModuleTool.Cli;
using Hexalith.Builds.ModuleTool.Tests.Workspace;
using Hexalith.Builds.Tooling.Diagnostics;
using Hexalith.Builds.Tooling.Manifest;
using Hexalith.Builds.Tooling.Runtime;
using Hexalith.Builds.Tooling.TestEnvironment;
using Hexalith.Builds.Tooling.Workspace;

using Shouldly;

using Xunit;

/// <summary>
/// Verifies readiness-aware startup, debug attach, and preserved diagnostics.
/// </summary>
// Finite startup assertions must not compete with independent SDK/process fixtures.
[Collection(nameof(PlatformManifestTestGrouping))]
public sealed class StartupReadinessTests
{
    /// <summary>Reports a required unready resource and preserves startup diagnostics for the complete selector.</summary>
    /// <returns>The unready resource and retained diagnostics assertions.</returns>
    [Fact]
    public async Task CompleteSelectorReportsUnreadyResourceAndKeepsDiagnosticsAsync()
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The fake AppHost toolchain uses POSIX scripts.");
        }

        CancellationToken token = TestContext.Current.CancellationToken;
        using WorkspaceGitFixture fixture = await CompleteEnvironmentFixture.CreateGitAsync().ConfigureAwait(true);
        (string manifest, _, _) = await CompleteEnvironmentFixture.PopulateGitAsync(fixture, package: false).ConfigureAwait(true);
        string appHost = await CompositionTestFiles.BuildFakeAppHostAsync(fixture.Directory, "status-unready", token).ConfigureAwait(true);
        SourceMapping mapping = await WorkspaceRootResolver.ResolveAsync(manifest, WorkspaceMode.Source, token).ConfigureAwait(true);
        CompositionEngine engine = new(Options(fixture.Directory, appHost) with
        {
            SourceMapping = mapping,
            PlatformModelBuildOverride = (_, _, _) => Task.FromResult(appHost),
            McpCliBuildOverride = (_, run, _) => Task.FromResult(PlatformManifestCommand.McpCliToolPath(run)),
        });

        CompositionStartResult failed = await engine.StartAsync(manifest, token).ConfigureAwait(true);

        failed.Session.ShouldBeNull();
        failed.Result.Diagnostics.ShouldContain(diagnostic => diagnostic.Field == "eventstore" && diagnostic.Message.Contains("HTTP 503", StringComparison.Ordinal));
        string runId = failed.RunId.ShouldNotBeNull();
        CompositionRunState state = (await engine.StateStore.TryReadAsync(runId, token).ConfigureAwait(true)).ShouldNotBeNull();
        File.Exists(Path.Combine(state.DiagnosticsPath.ShouldNotBeNull(), "summary.json")).ShouldBeTrue();
        state.EffectiveDeadlineModuleId.ShouldBe("conversations");
        state.StartupDurationSeconds.ShouldNotBeNull().ShouldBeGreaterThan(0);
    }

    /// <summary>Malformed explicit endpoint requests refuse before starting or resolving a manifest.</summary>
    /// <param name="port">The unsupported request spelling.</param>
    /// <returns>The usage refusal.</returns>
    [Theory]
    [InlineData("0")]
    [InlineData("65536")]
    [InlineData("-1")]
    [InlineData("12.5")]
    [InlineData("1e4")]
    [InlineData("")]
    public async Task ExplicitPortParsingRefusesInvalidRequestsAsync(string port)
    {
        using PlatformManifestTestWorkspace workspace = new();
        _ = LocalRunLifecycleFixture.Create(workspace);
        string manifest = Path.Combine(workspace.Root, "manifest.json");
        string assembly = typeof(ModuleCommandApplication).Assembly.Location;
        CompositionEngineOptions options = new(Path.Combine(workspace.Root, "unused-apphost"), assembly)
        {
            StateDirectory = Path.Combine(workspace.Root, "state"),
            WorkspaceRoot = Path.Combine(workspace.Root, "workspaces"),
            ExecutingToolCaptureOverride = () => throw new InvalidOperationException("The refused command must not start an owner."),
        };
        StringWriter output = new();
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable outputLifetime = output.ConfigureAwait(true);
        int exit = await ModuleCommandApplication.InvokeAsync(["test", "--manifest", manifest, "--profile", "verify", "--eventstore-port", port, "--output", "json"], output, TextWriter.Null, TestContext.Current.CancellationToken, assembly, options).ConfigureAwait(true);
        exit.ShouldBe((int)ToolExitCode.UsageOrManifest, output.ToString());
        using JsonDocument refusal = JsonDocument.Parse(output.ToString());
        refusal.RootElement.GetProperty("diagnostics").EnumerateArray().ShouldContain(value => value.GetProperty("ruleId").GetString() == "HXC001");
        Directory.Exists(options.StateDirectory).ShouldBeFalse();
        Directory.Exists(options.WorkspaceRoot).ShouldBeFalse();
    }

    /// <summary>The service refuses explicit ports with down, existing runs and invalid port values before loading a manifest.</summary>
    /// <param name="scenario">The unsupported service request.</param>
    /// <returns>The stable usage refusal and absence of allocated state.</returns>
    [Theory]
    [InlineData("down")]
    [InlineData("existing")]
    [InlineData("zero")]
    [InlineData("overflow")]
    public async Task ExplicitPortServiceRequiresFreshOwnerAsync(string scenario)
    {
        string root = CompositionTestFiles.CreateDirectory();
        try
        {
            int port = scenario switch { "zero" => 0, "overflow" => 65536, _ => 18080 };
            CompositionEngineOptions options = Options(root, Path.Combine(root, "unused")) with { EventStorePort = port };
            StringWriter output = new();
            await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable outputLifetime = output.ConfigureAwait(true);
            string manifest = CompositionTestFiles.CopyExecutableManifest(ExecutableManifest(), root);
            int exit = await ModuleCommandExecutionService.ExecuteAsync(scenario == "down" ? ModuleInvocationCommand.Down : ModuleInvocationCommand.Test, manifest, "full", null, null, ToolOutputFormat.Json, output, TestContext.Current.CancellationToken, runId: scenario == "existing" ? CompositionRunPlanFactory.NewRunId() : null, compositionOptions: options).ConfigureAwait(true);
            exit.ShouldBe((int)ToolExitCode.UsageOrManifest);
            using JsonDocument refusal = JsonDocument.Parse(output.ToString());
            refusal.RootElement.GetProperty("diagnostics").EnumerateArray().ShouldContain(value => value.GetProperty("ruleId").GetString() == "HXC002" && value.GetProperty("message").GetString() == "An explicit EventStore port must be 1-65535 and requires a fresh owner.");
            Directory.Exists(options.StateDirectory).ShouldBeFalse();
            Directory.Exists(options.WorkspaceRoot).ShouldBeFalse();
        }
        finally
        {
            CompositionTestFiles.Delete(root);
        }
    }

    /// <summary>The public command binds its exact requested endpoint and names a live managed blocker.</summary>
    /// <returns>The command, plan and conflict assertions.</returns>
    [Fact]
    public async Task ExplicitPortCommandForwardsAndNamesManagedOwnerAsync()
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The fake AppHost toolchain uses POSIX scripts.");
        }

        string root = CompositionTestFiles.CreateDirectory();
        string? ownerRunId = null;
        CompositionEngine? engine = null;
        try
        {
            string manifest = CompositionTestFiles.CopyExecutableManifest(ExecutableManifest(), root);
            string appHost = await CompositionTestFiles.BuildFakeAppHostAsync(root, "ready", TestContext.Current.CancellationToken).ConfigureAwait(true);
            CompositionEngineOptions options = Options(root, appHost);
            engine = new CompositionEngine(options);
            int port = CompositionPortAllocator.Allocate(1).EventStoreHttp;
            string request = port.ToString(CultureInfo.InvariantCulture);
            StringWriter output = new();
            await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable outputLifetime = output.ConfigureAwait(true);
            int exit = await ModuleCommandApplication.InvokeAsync(["debug", "--manifest", manifest, "--eventstore-port", request, "--output", "json"], output, TextWriter.Null, TestContext.Current.CancellationToken, typeof(ModuleCommandApplication).Assembly.Location, options).ConfigureAwait(true);
            exit.ShouldBe((int)ToolExitCode.Success, output.ToString());
            using JsonDocument document = JsonDocument.Parse(output.ToString());
            ownerRunId = document.RootElement.GetProperty("runId").GetString().ShouldNotBeNull();
            CompositionRunState state = (await engine.StateStore.TryReadAsync(ownerRunId, TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldNotBeNull();
            CompositionRunPlan plan = (await CompositionDocumentStore.TryReadAsync<CompositionRunPlan>(Path.Combine(state.Workspace, "plan.json"), TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldNotBeNull();
            plan.Ports.EventStoreHttp.ShouldBe(port);
            StringWriter challenger = new();
            await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable challengerLifetime = challenger.ConfigureAwait(true);
            int refused = await ModuleCommandApplication.InvokeAsync(["debug", "--manifest", manifest, "--eventstore-port", request, "--output", "json"], challenger, TextWriter.Null, TestContext.Current.CancellationToken, typeof(ModuleCommandApplication).Assembly.Location, options).ConfigureAwait(true);
            refused.ShouldBe((int)ToolExitCode.TopologyOrLifecycle, challenger.ToString());
            using JsonDocument conflict = JsonDocument.Parse(challenger.ToString());
            conflict.RootElement.GetProperty("diagnostics").EnumerateArray().ShouldContain(value => value.GetProperty("ruleId").GetString() == "HXR031" && value.GetProperty("message").GetString()!.Contains(ownerRunId, StringComparison.Ordinal));
            (await engine.StateStore.TryReadAsync(ownerRunId, TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldNotBeNull().Status.ShouldBe(CompositionRunStatus.Ready);
            engine.StateStore.Claims.ClaimedPorts().ShouldContain(port);
        }
        finally
        {
            if (ownerRunId is not null)
            {
                _ = await engine!.DownAsync(ownerRunId, CancellationToken.None).ConfigureAwait(true);
            }

            CompositionTestFiles.Delete(root);
        }
    }

    /// <summary>An unmanaged listener is reported with the exact requested endpoint and leaves no claims.</summary>
    /// <returns>The lifecycle refusal and cleanup assertions.</returns>
    [Fact]
    public async Task ExplicitPortCommandNamesUnmanagedEndpointAsync()
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The fake AppHost toolchain uses POSIX scripts.");
        }

        string root = CompositionTestFiles.CreateDirectory();
        try
        {
            string manifest = CompositionTestFiles.CopyExecutableManifest(ExecutableManifest(), root);
            string appHost = await CompositionTestFiles.BuildFakeAppHostAsync(root, "ready", TestContext.Current.CancellationToken).ConfigureAwait(true);
            CompositionEngineOptions options = Options(root, appHost);
            using TcpListener occupied = new(IPAddress.Loopback, 0);
            occupied.Start();
            string request = ((IPEndPoint)occupied.LocalEndpoint).Port.ToString(CultureInfo.InvariantCulture);
            StringWriter output = new();
            await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable outputLifetime = output.ConfigureAwait(true);
            int exit = await ModuleCommandApplication.InvokeAsync(["debug", "--manifest", manifest, "--eventstore-port", request, "--output", "json"], output, TextWriter.Null, TestContext.Current.CancellationToken, typeof(ModuleCommandApplication).Assembly.Location, options).ConfigureAwait(true);
            exit.ShouldBe((int)ToolExitCode.TopologyOrLifecycle, output.ToString());
            using JsonDocument refusal = JsonDocument.Parse(output.ToString());
            JsonElement diagnostics = refusal.RootElement.GetProperty("diagnostics");
            diagnostics.EnumerateArray().ShouldContain(value =>
                value.GetProperty("ruleId").GetString() == "HXR020" &&
                value.GetProperty("field").GetString() == "eventStorePort" &&
                value.GetProperty("message").GetString()!.StartsWith($"The requested EventStore endpoint 127.0.0.1:{request} could not be bound.", StringComparison.Ordinal));
            diagnostics.EnumerateArray().ShouldNotContain(value => value.GetProperty("ruleId").GetString() == "HXR023");
            string runId = refusal.RootElement.GetProperty("runId").GetString().ShouldNotBeNull();
            Directory.Exists(Path.Combine(options.WorkspaceRoot, runId)).ShouldBeFalse();
            new CompositionResourceClaimStore(options.StateDirectory).ClaimedPorts().ShouldBeEmpty();
        }
        finally
        {
            CompositionTestFiles.Delete(root);
        }
    }

    /// <summary>Interruption observation precedes delayed identity/issuance bookkeeping.</summary>
    /// <param name="cancelled">Whether setup was cancelled rather than timed out.</param>
    /// <returns>The first result, state and summary timestamp assertions.</returns>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    [System.Diagnostics.CodeAnalysis.SuppressMessage("Major Code Smell", "S2925:Do not use Thread.Sleep in a test", Justification = "The capture seam is synchronous; this deliberate delay represents post-observation hashing.")]
    public async Task ReviewSetupObservationPrecedesDelayedCaptureAsync(bool cancelled)
    {
        using PlatformManifestTestWorkspace workspace = new();
        (ModuleTestSelection selected, _) = LocalRunLifecycleFixture.Create(workspace);
        ExecutingToolIdentity identity = ExecutingToolIdentity.Capture();
        DateTimeOffset captureStarted = default;
        CompositionEngine engine = new(LocalRunLifecycleFixture.Options(workspace.Root, selected) with
        {
            RetainOnFailure = false,
            ExecutingToolCaptureOverride = () =>
            {
                captureStarted = DateTimeOffset.UtcNow;
                Thread.Sleep(300);
                return identity;
            },
        });
        CompositionEffectiveDeadline deadline = new(600, false, null, null);
        CompositionStartResult stopped = cancelled
            ? await engine.ReportSetupCancellationAsync(selected.RequestedAtUtc, deadline).ConfigureAwait(true)
            : await engine.ReportSetupTimeoutAsync(selected.RequestedAtUtc, deadline).ConfigureAwait(true);
        string directory = Path.Combine(engine.StateStore.Directory, "diagnostics", stopped.RunId!);
        CompositionRunState state = (await CompositionDocumentStore.ReadIfExistsAsync<CompositionRunState>(Path.Combine(directory, "owner.json"), TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldNotBeNull();
        state.StartupObservedAtUtc.ShouldNotBeNull().ShouldBeLessThanOrEqualTo(captureStarted);
        state.StartupDurationSeconds.ShouldNotBeNull().ShouldBeLessThan((DateTimeOffset.UtcNow - selected.RequestedAtUtc).TotalSeconds - 0.25);
        JsonElement result = TestEnvironmentContractReader.ReadResult(Path.Combine(directory, "test-result.json"), TestContext.Current.CancellationToken).Document.ShouldNotBeNull();
        result.GetProperty("bindings").GetProperty("deadlines").GetProperty("startup").GetProperty("actualDurationSeconds").GetDouble().ShouldBe(state.StartupDurationSeconds.Value);
        using JsonDocument summary = JsonDocument.Parse(await File.ReadAllBytesAsync(Path.Combine(directory, "summary.json"), TestContext.Current.CancellationToken).ConfigureAwait(true));
        summary.RootElement.GetProperty("durationSeconds").GetDouble().ShouldBe(state.StartupDurationSeconds.Value);
    }

    /// <summary>A selected-suite prerequisite refusal before any run identity issues no state, receipt or retained owner.</summary>
    /// <returns>The unchanged unavailable-refusal assertions.</returns>
    [Fact]
    public async Task ReviewSelectedPrerequisiteRefusalIssuesNoRunAsync()
    {
        using PlatformManifestTestWorkspace workspace = new();
        (CompositionEngineOptions options, string manifest) = await SelectedEngineOptionsAsync(workspace).ConfigureAwait(true);
        options = options with { AspireCommand = Path.Combine(workspace.Root, "missing-aspire"), CiOwnerReceiptPath = Path.Combine(workspace.Root, "receipt.json") };
        CompositionStartResult started = await new CompositionEngine(options).StartAsync(manifest, TestContext.Current.CancellationToken).ConfigureAwait(true);
        started.RunId.ShouldBeNull();
        started.Result.Status.ShouldBe("unavailable");
        started.Result.Outcome.ExitCode.ShouldBe(ToolExitCode.PrerequisiteUnavailable);
        Directory.Exists(Path.Combine(options.StateDirectory, "diagnostics")).ShouldBeFalse();
        File.Exists(options.CiOwnerReceiptPath).ShouldBeFalse();
    }

    /// <summary>Selected setup cancellation before the declared deadline is known propagates to the caller's reporter.</summary>
    /// <returns>The propagated cancellation and unissued-run assertions.</returns>
    [Fact]
    public async Task ReviewSelectedCancellationBeforeDeadlineResolutionPropagatesAsync()
    {
        using PlatformManifestTestWorkspace workspace = new();
        (CompositionEngineOptions options, string manifest) = await SelectedEngineOptionsAsync(workspace).ConfigureAwait(true);
        using CancellationTokenSource cancelled = new();
        await cancelled.CancelAsync().ConfigureAwait(true);
        _ = await Should.ThrowAsync<OperationCanceledException>(() => new CompositionEngine(options).StartAsync(manifest, cancelled.Token)).ConfigureAwait(true);
        Directory.Exists(Path.Combine(options.StateDirectory, "diagnostics")).ShouldBeFalse();
    }

    /// <summary>Owner cancellation after the declared deadline is known publishes a contained cancelled setup result.</summary>
    /// <returns>The cancelled result, owner cause and reader assertions.</returns>
    [Fact]
    public async Task ReviewSelectedCancellationDuringProbePublishesCancelledResultAsync()
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The fake Aspire CLI uses POSIX shell scripts.");
        }

        using PlatformManifestTestWorkspace workspace = new();
        (CompositionEngineOptions options, string manifest) = await SelectedEngineOptionsAsync(workspace).ConfigureAwait(true);
        string marker = Path.Combine(workspace.Root, "aspire-probe-started");
        string aspire = Path.Combine(workspace.Root, "slow-aspire");
        CompositionTestFiles.WriteScript(aspire, "touch '" + marker + "'\nsleep 20\n");
        options = options with { AspireCommand = aspire, AspireProbeTimeout = TimeSpan.FromSeconds(15), RetainOnFailure = false };
        using CancellationTokenSource owner = CancellationTokenSource.CreateLinkedTokenSource(TestContext.Current.CancellationToken);
        Task<CompositionStartResult> starting = new CompositionEngine(options).StartAsync(manifest, owner.Token);
        Stopwatch waited = Stopwatch.StartNew();
        while (!File.Exists(marker) && !starting.IsCompleted && waited.Elapsed < TimeSpan.FromSeconds(30))
        {
            await Task.Delay(TimeSpan.FromMilliseconds(50), TestContext.Current.CancellationToken).ConfigureAwait(true);
        }

        File.Exists(marker).ShouldBeTrue();
        await owner.CancelAsync().ConfigureAwait(true);
        CompositionStartResult started = await starting.ConfigureAwait(true);
        started.Result.Status.ShouldBe("cancelled");
        started.Result.Outcome.ExitCode.ShouldBe(ToolExitCode.Cancelled);
        string runId = started.RunId.ShouldNotBeNull();
        TestEnvironmentContractReadResult read = TestEnvironmentContractReader.ReadResult(Path.Combine(options.StateDirectory, "diagnostics", runId, "test-result.json"), TestContext.Current.CancellationToken);
        read.IsValid.ShouldBeTrue(string.Join(';', read.Diagnostics.Select(item => item.Message)));
        read.Document!.Value.GetProperty("terminal").GetProperty("cause").GetString().ShouldBe("run-cancelled");
    }

    /// <summary>Delayed deletion cannot change first startup observations, including setup cancellation.</summary>
    /// <param name="cancelled">Whether setup ends by explicit owner cancellation.</param>
    /// <returns>The first/final result, durable state, summary and delayed-teardown assertions.</returns>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task StartupObservationExcludesDelayedTeardownAsync(bool cancelled)
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The delayed Docker double uses POSIX scripts.");
        }

        using PlatformManifestTestWorkspace workspace = new();
        (ModuleTestSelection selected, _) = LocalRunLifecycleFixture.Create(workspace);
        selected = selected with { RequestedAtUtc = DateTimeOffset.UtcNow.AddSeconds(-2) };
        string firstPath = Path.Combine(workspace.Root, "first-result.json");
        string docker = Path.Combine(workspace.Root, "delayed-docker");
        string delayedDocker = "for result in '" + workspace.Root + "/state/diagnostics/'*/test-result.json; do\n"
            + "  if [ -f \"$result\" ] && [ ! -f '" + firstPath + "' ]; then cp \"$result\" '" + firstPath + "'; fi\n"
            + "done\nsleep 0.3\nexit 0\n";
        CompositionTestFiles.WriteScript(docker, delayedDocker);
        CompositionEngine engine = new(LocalRunLifecycleFixture.Options(workspace.Root, selected) with { DockerCommand = docker, RetainOnFailure = false, StopTimeout = TimeSpan.FromSeconds(4) });
        CompositionEffectiveDeadline deadline = new(1, true, "controlled delayed teardown", "sample");
        Stopwatch elapsed = Stopwatch.StartNew();
        CompositionStartResult stopped = cancelled
            ? await engine.ReportSetupCancellationAsync(selected.RequestedAtUtc, deadline).ConfigureAwait(true)
            : await engine.ReportSetupTimeoutAsync(selected.RequestedAtUtc, deadline).ConfigureAwait(true);
        string runId = stopped.RunId.ShouldNotBeNull();
        string directory = Path.Combine(engine.StateStore.Directory, "diagnostics", runId);
        TestEnvironmentContractReadResult firstRead = TestEnvironmentContractReader.ReadResult(firstPath, TestContext.Current.CancellationToken);
        firstRead.IsValid.ShouldBeTrue();
        TestEnvironmentContractReadResult finalRead = TestEnvironmentContractReader.ReadResult(Path.Combine(directory, "test-result.json"), TestContext.Current.CancellationToken);
        finalRead.IsValid.ShouldBeTrue();
        JsonElement first = firstRead.Document!.Value;
        JsonElement final = finalRead.Document!.Value;
        JsonElement startup = first.GetProperty("bindings").GetProperty("deadlines").GetProperty("startup");
        double duration = startup.GetProperty("actualDurationSeconds").GetDouble();
        duration.ShouldBeGreaterThanOrEqualTo(2);
        elapsed.Elapsed.TotalSeconds.ShouldBeGreaterThan(0.3);
        (DateTimeOffset.UtcNow - selected.RequestedAtUtc).TotalSeconds.ShouldBeGreaterThan(duration + 0.25);
        JsonElement.DeepEquals(startup, final.GetProperty("bindings").GetProperty("deadlines").GetProperty("startup")).ShouldBeTrue();
        JsonElement.DeepEquals(first.GetProperty("terminal"), final.GetProperty("terminal")).ShouldBeTrue();
        first.GetProperty("terminal").GetProperty("cause").GetString().ShouldBe(cancelled ? "run-cancelled" : "startup-timeout");
        CompositionRunState owner = (await CompositionDocumentStore.ReadIfExistsAsync<CompositionRunState>(Path.Combine(directory, "owner.json"), TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldNotBeNull();
        owner.StartupDurationSeconds.ShouldBe(duration);
        _ = owner.StartupObservedAtUtc.ShouldNotBeNull();
        owner.StartupInterruptionObserved.ShouldBeFalse();
        using JsonDocument summary = JsonDocument.Parse(await File.ReadAllBytesAsync(Path.Combine(directory, "summary.json"), TestContext.Current.CancellationToken).ConfigureAwait(true));
        summary.RootElement.GetProperty("durationSeconds").GetDouble().ShouldBe(duration);
        final.GetProperty("termination").GetProperty("ownedWork").EnumerateArray().ShouldAllBe(item => item.GetProperty("status").GetString() == "not-applicable");
    }

    /// <summary>Verifies the schema default is 600 seconds and is not labelled an override.</summary>
    [Fact]
    public void DefaultDeadlineIsSixHundredSeconds()
    {
        CompositionEngineOptions options = new("apphost.dll", "runner.dll");
        options.ReadinessTimeout.ShouldBe(TimeSpan.FromSeconds(SupportedPlatformManifestSchemas.DefaultStartupTimeoutSeconds));
        CompositionEffectiveDeadline deadline = CompositionStartupDeadlineResolver.Resolve(null, options.ReadinessTimeout);
        deadline.TimeoutSeconds.ShouldBe(600);
        deadline.IsOverride.ShouldBeFalse();
        deadline.ModuleId.ShouldBeNull();
        deadline.Justification.ShouldBeNull();
    }

    /// <summary>Verifies the largest finite override wins and non-finite values are ignored.</summary>
    [Fact]
    public void LargestFiniteOverrideWins()
    {
        PlatformModuleDeclaration billing = Declaration("""
            {"identity":{"moduleId":"billing"},"lifecycle":{"startup":{"override":{"timeoutSeconds":900,"justification":"billing warmup"}}}}
            """);
        PlatformModuleDeclaration orders = Declaration("""
            {"identity":{"moduleId":"orders"},"lifecycle":{"startup":{"override":{"timeoutSeconds":1200,"justification":"orders replay"}}}}
            """);
        PlatformModuleDeclaration unbounded = Declaration("""
            {"identity":{"moduleId":"events"},"lifecycle":{"startup":{"override":{"timeoutSeconds":1e309,"justification":"unbounded"}}}}
            """);
        PlatformModuleDeclaration unrepresentable = Declaration("""
            {"identity":{"moduleId":"huge"},"lifecycle":{"startup":{"override":{"timeoutSeconds":1e308,"justification":"overflow"}}}}
            """);

        CompositionEffectiveDeadline selected = CompositionStartupDeadlineResolver.Resolve([billing, orders, unbounded, unrepresentable], TimeSpan.FromSeconds(600));

        selected.TimeoutSeconds.ShouldBe(1200);
        selected.Timeout.ShouldBe(TimeSpan.FromSeconds(1200));
        selected.IsOverride.ShouldBeTrue();
        selected.ModuleId.ShouldBe("orders");
        selected.Justification.ShouldBe("orders replay");
        CompositionStartupClock.Remaining(null, DateTimeOffset.UtcNow).ShouldBe(TimeSpan.FromSeconds(600));
        CompositionStartupClock.Remaining(DateTimeOffset.UtcNow.AddSeconds(-5), DateTimeOffset.UtcNow).ShouldBe(TimeSpan.Zero);
        CompositionLaunchConfiguration.ProjectConfiguration(WorkspaceMode.Source, false).ShouldBe("Debug");
        CompositionLaunchConfiguration.ProjectConfiguration(WorkspaceMode.Package, false).ShouldBe("Release");
        CompositionLaunchConfiguration.ProjectConfiguration(WorkspaceMode.Package, true).ShouldBe("Debug");
    }

    /// <summary>Verifies <c>debug</c> is a public command and package mode is refused.</summary>
    /// <returns>The command assertion.</returns>
    [Fact]
    public async Task DebugIsRegisteredAndRefusesPackageModeAsync()
    {
        StringWriter debugOutput = new();
        await using (debugOutput.ConfigureAwait(true))
        {
            int debugExit = await ModuleCommandApplication.InvokeAsync(
                ["debug", "--manifest", "missing.json", "--output", "json"],
                debugOutput,
                TextWriter.Null,
                TestContext.Current.CancellationToken).ConfigureAwait(true);
            debugExit.ShouldNotBe((int)ToolExitCode.Success);
            debugOutput.ToString().ShouldNotContain("HXC001");
        }

        StringWriter packageOutput = new();
        await using (packageOutput.ConfigureAwait(true))
        {
            int packageExit = await ModuleCommandApplication.InvokeAsync(
                ["debug", "--manifest", "missing.json", "--mode", "package", "--output", "json"],
                packageOutput,
                TextWriter.Null,
                TestContext.Current.CancellationToken).ConfigureAwait(true);
            packageExit.ShouldBe((int)ToolExitCode.UsageOrManifest);
            packageOutput.ToString().ShouldContain("HXC001");
        }
    }

    /// <summary>Verifies a ready run records duration, results and the default deadline, and debug reports process ids.</summary>
    /// <returns>The ready-run assertion.</returns>
    /// <param name="debugAttach">Whether launcher ids are requested.</param>
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task ReadyRunRecordsDeadlineAndDebugProcessIdsAsync(bool debugAttach)
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The fake AppHost toolchain uses POSIX scripts.");
        }

        string root = CompositionTestFiles.CreateDirectory();
        try
        {
            string appHost = await CompositionTestFiles.BuildFakeAppHostAsync(root, "ready", TestContext.Current.CancellationToken).ConfigureAwait(true);
            CompositionEngine debugEngine = new(Options(root, appHost) with
            {
                ReadinessTimeout = TimeSpan.FromSeconds(600),
                DebugAttach = debugAttach,
            });

            CompositionStartResult result = await debugEngine.StartAsync(ExecutableManifest(), TestContext.Current.CancellationToken).ConfigureAwait(true);
            try
            {
                string? failure = result.Result.Diagnostics.Count == 0 ? null : result.Result.Diagnostics[0].Message;
                result.IsReady.ShouldBeTrue(failure);
                debugEngine.StateStore.Claims.ClaimedPorts().IsSupersetOf(result.Session!.Plan.Ports.ToList()).ShouldBeTrue();
                CompositionRunState? state = await debugEngine.StateStore.TryReadAsync(result.RunId!, TestContext.Current.CancellationToken).ConfigureAwait(true);
                _ = state.ShouldNotBeNull();
                state.Status.ShouldBe(CompositionRunStatus.Ready);
                state.StartupDurationSeconds.ShouldNotBeNull().ShouldBeGreaterThan(0);
                state.StartupDurationSeconds.ShouldBe(result.Session.Readiness.StartupDurationSeconds);
                _ = state.StartupObservedAtUtc.ShouldNotBeNull();
                _ = state.ExecutingTool.ShouldNotBeNull();
                state.EffectiveDeadlineSeconds.ShouldBe(600);
                state.EffectiveDeadlineIsOverride.ShouldBeFalse();
                state.ReadinessResults.ShouldContain(resource => resource.Name == "eventstore" && resource.State == "Healthy");
                state.ProjectProcessIds.ShouldBe(debugAttach ? [4242] : []);
                if (debugAttach)
                {
                    result.Result.Diagnostics.ShouldContain(diagnostic => diagnostic.Message.Contains("launcher process id '4242'", StringComparison.Ordinal));
                }
                else
                {
                    result.Result.Diagnostics.ShouldNotContain(diagnostic => diagnostic.Message.Contains("launcher process id", StringComparison.Ordinal));
                }
            }
            finally
            {
                if (result.Session is not null)
                {
                    _ = await debugEngine.DownAsync(result.Session, TestContext.Current.CancellationToken).ConfigureAwait(true);
                    debugEngine.StateStore.Claims.ClaimedPorts().ShouldBeEmpty();
                }
            }

            (await debugEngine.StateStore.TryReadAsync(result.RunId!, TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldBeNull();
        }
        finally
        {
            CompositionTestFiles.Delete(root);
        }
    }

    /// <summary>Verifies the engine uses a declared override instead of the shorter fallback.</summary>
    /// <returns>The override assertion.</returns>
    [Fact]
    public async Task DeclaredOverrideReplacesFallbackDeadlineAsync()
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The fake AppHost toolchain uses POSIX scripts.");
        }

        using PlatformManifestTestWorkspace workspace = new();
        workspace.Change("modules.0.lifecycle.tasks.0.scope", "\"recovery\"");
        workspace.Change("modules.0.lifecycle.startup", "{\"defaultTimeoutSeconds\":600,\"override\":{\"timeoutSeconds\":900,\"justification\":\"needs more time\"}}");
        string appHost = await CompositionTestFiles.BuildFakeAppHostAsync(workspace.Root, "ready", TestContext.Current.CancellationToken).ConfigureAwait(true);
        CompositionEngine engine = new(Options(workspace.Root, appHost) with
        {
            ReadinessTimeout = TimeSpan.FromSeconds(30),
            SourceMapping = Mapping(workspace.Root),
            PlatformModelBuildOverride = (_, _, _) => Task.FromResult(appHost),
        });

        CompositionStartResult result = await engine.StartAsync(workspace.Save(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        try
        {
            string? failure = result.Result.Diagnostics.Count == 0 ? null : result.Result.Diagnostics[0].Message;
            result.IsReady.ShouldBeTrue(failure);
            CompositionRunState? state = await engine.StateStore.TryReadAsync(result.RunId!, TestContext.Current.CancellationToken).ConfigureAwait(true);
            _ = state.ShouldNotBeNull();
            state.EffectiveDeadlineSeconds.ShouldBe(900);
            state.EffectiveDeadlineIsOverride.ShouldBeTrue();
            state.EffectiveDeadlineModuleId.ShouldBe("sample");
            state.EffectiveDeadlineJustification.ShouldBe("needs more time");
            state.StartupDurationSeconds.ShouldNotBeNull().ShouldBeGreaterThan(0);
        }
        finally
        {
            if (result.Session is not null)
            {
                _ = await engine.DownAsync(result.Session, TestContext.Current.CancellationToken).ConfigureAwait(true);
            }
        }
    }

    /// <summary>Verifies a deadline timeout lists every unready resource and keeps diagnostics after teardown.</summary>
    /// <returns>The timeout assertion.</returns>
    [Fact]
    public async Task TimeoutListsEveryUnreadyResourceAndPreservesDiagnosticsAsync()
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The fake AppHost toolchain uses POSIX scripts.");
        }

        string root = CompositionTestFiles.CreateDirectory();
        try
        {
            string appHost = await CompositionTestFiles.BuildFakeAppHostAsync(root, "unready", TestContext.Current.CancellationToken).ConfigureAwait(true);
            CompositionEngine engine = new(Options(root, appHost) with { ReadinessTimeout = TimeSpan.FromSeconds(8) });
            CompositionStartResult result = await engine.StartAsync(ExecutableManifest(), TestContext.Current.CancellationToken).ConfigureAwait(true);

            result.Session.ShouldBeNull();
            result.Result.Outcome.RuleId.ShouldBe("HXR021");
            result.Result.Diagnostics.Select(diagnostic => diagnostic.Field).ShouldBe(["orders", "billing"], ignoreOrder: true);
            string output = string.Join('\n', result.Result.Diagnostics.Select(diagnostic => diagnostic.Message));
            output.ShouldContain("HTTP 503");
            output.ShouldContain("connection-unavailable");
            output.ShouldContain("diagnostics='");
            _ = result.RunId.ShouldNotBeNull();
            Directory.Exists(Path.Combine(root, "workspaces", result.RunId)).ShouldBeFalse();
            CompositionRunState? state = await engine.StateStore.TryReadAsync(result.RunId, TestContext.Current.CancellationToken).ConfigureAwait(true);
            _ = state.ShouldNotBeNull();
            _ = state.DiagnosticsPath.ShouldNotBeNull();
            string observed = await File.ReadAllTextAsync(Path.Combine(state.DiagnosticsPath, "observed.txt"), TestContext.Current.CancellationToken).ConfigureAwait(true);
            observed.ShouldBe("apphost.stdout.observed" + Environment.NewLine);
            observed.ShouldNotContain("HTTP 503");
            Directory.Exists(state.DiagnosticsPath).ShouldBeTrue();
            File.Exists(Path.Combine(state.DiagnosticsPath, "summary.json")).ShouldBeTrue();
            state.EffectiveDeadlineSeconds.ShouldBe(8);
            state.StartupDurationSeconds.ShouldNotBeNull().ShouldBeGreaterThan(0);
        }
        finally
        {
            CompositionTestFiles.Delete(root);
        }
    }

    /// <summary>Verifies a startup task that fails before the deadline is named and diagnostics survive teardown.</summary>
    /// <param name="selected">Whether a declared suite requires a durable v1 terminal result.</param>
    /// <returns>The task-failure assertion.</returns>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task StartupTaskFailureNamesTheTaskAndPreservesDiagnosticsAsync(bool selected)
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The fake AppHost toolchain uses POSIX scripts.");
        }

        using PlatformManifestTestWorkspace workspace = new();
        CompositionTestFiles.WriteScript(Path.Combine(workspace.Root, "fail.sh"), "exit 1");
        workspace.Change("modules.0.lifecycle.tasks.0.executable", "\"fail.sh\"");
        ModuleTestSelection? suite = null;
        if (selected)
        {
            workspace.Change("modules.0.tests", "[{\"name\":\"verify\",\"executor\":\"python3\",\"entry\":\"runner.py\",\"reportFormat\":\"trx\",\"executionTimeoutSeconds\":30,\"stopTimeoutSeconds\":5,\"mode\":\"source\"}]");
            await File.WriteAllTextAsync(Path.Combine(workspace.Root, "runner.py"), "raise AssertionError('No test child may run')", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string manifest = workspace.Save();
            suite = ModuleTestSelection.Select(PlatformManifestValidator.Validate([manifest], TestContext.Current.CancellationToken).Declarations!, "verify", manifest, DateTimeOffset.UtcNow);
        }

        string appHost = await CompositionTestFiles.BuildFakeAppHostAsync(workspace.Root, "ready", TestContext.Current.CancellationToken).ConfigureAwait(true);
        CompositionEngine engine = new(Options(workspace.Root, appHost) with
        {
            ReadinessTimeout = TimeSpan.FromSeconds(selected ? 600 : 60),
            SelectedTest = suite,
            SourceMapping = Mapping(workspace.Root),
            PlatformModelBuildOverride = (_, _, _) => Task.FromResult(appHost),
        });

        CompositionStartResult result = await engine.StartAsync(workspace.Save(), TestContext.Current.CancellationToken).ConfigureAwait(true);

        result.Session.ShouldBeNull();
        result.Result.Outcome.RuleId.ShouldBe("HXR021");
        result.Result.Diagnostics.ShouldContain(diagnostic => diagnostic.Message.Contains("verify", StringComparison.Ordinal));
        _ = result.RunId.ShouldNotBeNull();
        Directory.Exists(Path.Combine(workspace.Root, "workspaces", result.RunId)).ShouldBeFalse();
        CompositionRunState? state = await engine.StateStore.TryReadAsync(result.RunId, TestContext.Current.CancellationToken).ConfigureAwait(true);
        string diagnosticsPath = Path.Combine(engine.StateStore.Directory, "diagnostics", result.RunId);
        if (selected)
        {
            state.ShouldBeNull();
        }
        else
        {
            state.ShouldNotBeNull().DiagnosticsPath.ShouldBe(diagnosticsPath);
        }

        File.Exists(Path.Combine(diagnosticsPath, "summary.json")).ShouldBeTrue();
        using JsonDocument summary = JsonDocument.Parse(await File.ReadAllTextAsync(Path.Combine(diagnosticsPath, "summary.json"), TestContext.Current.CancellationToken).ConfigureAwait(true));
        summary.RootElement.GetProperty("effectiveDeadlineSeconds").GetDouble().ShouldBe(selected ? 600 : 60);
        summary.RootElement.GetProperty("durationSeconds").GetDouble().ShouldBeGreaterThan(0);
        summary.RootElement.GetProperty("failingTask").GetString().ShouldBe("sample/verify");
        result.Result.Diagnostics.ShouldContain(diagnostic => diagnostic.Message.Contains("failed before", StringComparison.Ordinal));
        result.Result.Diagnostics.ShouldNotContain(diagnostic => diagnostic.Message.Contains("deadline elapsed", StringComparison.Ordinal));
        if (selected)
        {
            JsonElement terminal = CleanedStartupResult(diagnosticsPath, result.RunId, suite!, "startup-failure", 600);
            terminal.GetProperty("terminal").GetProperty("recordedAt").GetDateTimeOffset().ShouldBeLessThan(suite!.RequestedAtUtc.AddSeconds(600));
        }
    }

    /// <summary>Verifies a per-start task becomes ready only when its arguments are supplied.</summary>
    /// <returns>The zero-exit assertion.</returns>
    [Fact]
    public async Task StartupTaskReadyRequiresItsArgumentsAsync()
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The fake AppHost toolchain uses POSIX scripts.");
        }

        using PlatformManifestTestWorkspace workspace = new();
        CompositionTestFiles.WriteScript(Path.Combine(workspace.Root, "check.sh"), "[ \"$1\" = \"expected\" ] || exit 1\nexit 0\n");
        workspace.Change("modules.0.lifecycle.tasks.0.executable", "\"check.sh\"");
        workspace.Change("modules.0.lifecycle.tasks.0.arguments", "[\"expected\"]");
        workspace.Change("modules.0.tests", "[{\"name\":\"verify\",\"executor\":\"python3\",\"entry\":\"runner.py\",\"reportFormat\":\"trx\",\"executionTimeoutSeconds\":120,\"stopTimeoutSeconds\":5,\"mode\":\"source\"}]");
        await File.WriteAllTextAsync(Path.Combine(workspace.Root, "runner.py"), "# suite identity fixture", TestContext.Current.CancellationToken).ConfigureAwait(true);
        string manifest = workspace.Save();
        ModuleTestSelection selected = ModuleTestSelection.Select(PlatformManifestValidator.Validate([manifest], TestContext.Current.CancellationToken).Declarations!, "verify", manifest, DateTimeOffset.UtcNow).ShouldNotBeNull();
        SourceMapping mapping = Mapping(workspace.Root);
        IReadOnlyList<PlatformModuleDeclaration> closure = CompositionDeclarationClosure.Load(new CompositionDeclarationOptions(mapping, [manifest]) { ActiveModule = selected.ModuleId });
        string expectedIdentity = Hexalith.Builds.Tooling.TestEnvironment.TestEnvironmentDescriptorWriter.CompositionIdentity(closure, selected);
        string appHost = await CompositionTestFiles.BuildFakeAppHostAsync(workspace.Root, "ready", TestContext.Current.CancellationToken).ConfigureAwait(true);
        CompositionEngine engine = new(Options(workspace.Root, appHost) with
        {
            SelectedTest = selected,
            ReadinessTimeout = TimeSpan.FromSeconds(600),
            SourceMapping = mapping,
            PlatformModelBuildOverride = (_, _, _) => Task.FromResult(appHost),
        });

        CompositionStartResult result = await engine.StartAsync(manifest, TestContext.Current.CancellationToken).ConfigureAwait(true);
        try
        {
            string? failure = result.Result.Diagnostics.Count == 0 ? null : result.Result.Diagnostics[0].Message;
            result.IsReady.ShouldBeTrue(failure);
            result.Session!.Plan.SelectedTest.ShouldBe(selected);
            result.Session.Plan.CompositionContentIdentity.ShouldBe(expectedIdentity);
            CompositionRunPlan persisted = (await CompositionDocumentStore.TryReadAsync<CompositionRunPlan>(Path.Combine(result.Session.Plan.Workspace, "plan.json"), TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldNotBeNull();
            persisted.CompositionContentIdentity.ShouldBe(expectedIdentity);
            CompositionStartupTaskResult task = result.Session.Readiness.StartupTaskResults.ShouldHaveSingleItem();
            task.TaskId.ShouldBe("sample/verify");
            task.Status.ShouldBe("passed");
            _ = task.StartedAt.ShouldNotBeNull();
            task.FinishedAt.ShouldNotBeNull().ShouldBeGreaterThanOrEqualTo(task.StartedAt.Value);
        }
        finally
        {
            if (result.Session is not null)
            {
                _ = await engine.DownAsync(result.Session, TestContext.Current.CancellationToken).ConfigureAwait(true);
            }
        }
    }

    /// <summary>Verifies a startup task that outlives the deadline reports expiry and does not run to completion.</summary>
    /// <param name="selected">Whether the test command supplies an externally bounded startup token.</param>
    /// <returns>The bounded-task assertion.</returns>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task StartupTaskIsStoppedAtTheDeadlineAsync(bool selected)
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The fake AppHost toolchain uses POSIX scripts.");
        }

        using PlatformManifestTestWorkspace workspace = new();
        CompositionTestFiles.WriteScript(Path.Combine(workspace.Root, "slow.sh"), "touch task-started\nsleep 60\n");
        workspace.Change("modules.0.lifecycle.tasks.0.executable", "\"slow.sh\"");
        ModuleTestSelection? suite = null;
        if (selected)
        {
            workspace.Change("modules.0.lifecycle.startup", "{\"override\":{\"timeoutSeconds\":15,\"justification\":\"Finite startup task deadline regression\"}}");
            workspace.Change("modules.0.tests", "[{\"name\":\"verify\",\"executor\":\"python3\",\"entry\":\"runner.py\",\"reportFormat\":\"trx\",\"executionTimeoutSeconds\":30,\"stopTimeoutSeconds\":5,\"mode\":\"source\"}]");
            await File.WriteAllTextAsync(Path.Combine(workspace.Root, "runner.py"), "raise AssertionError('No test child may run')", TestContext.Current.CancellationToken).ConfigureAwait(true);
            string manifest = workspace.Save();
            suite = ModuleTestSelection.Select(PlatformManifestValidator.Validate([manifest], TestContext.Current.CancellationToken).Declarations!, "verify", manifest, DateTimeOffset.UtcNow);
        }

        string appHost = await CompositionTestFiles.BuildFakeAppHostAsync(workspace.Root, "ready", TestContext.Current.CancellationToken).ConfigureAwait(true);
        CompositionEngine engine = new(Options(workspace.Root, appHost) with
        {
            ReadinessTimeout = TimeSpan.FromSeconds(15),
            SelectedTest = suite,
            SelectedExecutionOwnerToken = selected ? TestContext.Current.CancellationToken : null,
            SourceMapping = Mapping(workspace.Root),
            PlatformModelBuildOverride = (_, _, _) => Task.FromResult(appHost),
        });

        using CancellationTokenSource startup = CancellationTokenSource.CreateLinkedTokenSource(TestContext.Current.CancellationToken);
        startup.CancelAfter(TimeSpan.FromSeconds(15));
        System.Diagnostics.Stopwatch stopwatch = System.Diagnostics.Stopwatch.StartNew();
        CompositionStartResult result = await engine.StartAsync(workspace.Save(), selected ? startup.Token : TestContext.Current.CancellationToken).ConfigureAwait(true);
        stopwatch.Stop();

        File.Exists(Path.Combine(workspace.Root, "task-started")).ShouldBeTrue("The fixture must reach the task phase before testing its deadline diagnostic. " + string.Join(" | ", result.Result.Diagnostics.Select(diagnostic => diagnostic.Message)));
        result.Session.ShouldBeNull();
        result.Result.Outcome.RuleId.ShouldBe("HXR021");
        result.Result.Diagnostics.ShouldContain(diagnostic => diagnostic.Message.Contains("within the readiness bound", StringComparison.Ordinal));
        result.Result.Diagnostics.ShouldContain(diagnostic => diagnostic.Message.Contains("startup task '", StringComparison.Ordinal) && diagnostic.Message.Contains("had not finished", StringComparison.Ordinal), string.Join(" | ", result.Result.Diagnostics.Select(diagnostic => diagnostic.Message)));
        result.Result.Diagnostics.ShouldNotContain(diagnostic => diagnostic.Message.Contains("failed before", StringComparison.Ordinal));
        string runId = result.RunId.ShouldNotBeNull();
        CompositionRunState? state = await engine.StateStore.TryReadAsync(runId, TestContext.Current.CancellationToken).ConfigureAwait(true);
        string diagnosticsPath = Path.Combine(engine.StateStore.Directory, "diagnostics", runId);
        if (selected)
        {
            state.ShouldBeNull();
        }
        else
        {
            state.ShouldNotBeNull().DiagnosticsPath.ShouldBe(diagnosticsPath);
        }

        using JsonDocument summary = JsonDocument.Parse(await File.ReadAllTextAsync(Path.Combine(diagnosticsPath, "summary.json"), TestContext.Current.CancellationToken).ConfigureAwait(true));
        summary.RootElement.GetProperty("effectiveDeadlineSeconds").GetDouble().ShouldBe(15);
        summary.RootElement.GetProperty("effectiveDeadlineIsOverride").GetBoolean().ShouldBe(selected);
        summary.RootElement.GetProperty("durationSeconds").GetDouble().ShouldBeGreaterThan(0);
        Directory.Exists(Path.Combine(workspace.Root, "workspaces", runId)).ShouldBeFalse();
        summary.RootElement.GetProperty("failingTask").ValueKind.ShouldBe(JsonValueKind.Null);
        stopwatch.Elapsed.ShouldBeLessThan(TimeSpan.FromSeconds(30));
        if (selected)
        {
            JsonElement terminal = CleanedStartupResult(diagnosticsPath, runId, suite!, "startup-timeout", 15, declaredOverride: true);
            terminal.GetProperty("terminal").GetProperty("recordedAt").GetDateTimeOffset().ShouldBeGreaterThanOrEqualTo(suite!.RequestedAtUtc.AddSeconds(15));
        }
    }

    /// <summary>Verifies the task's local deadline returns expiry rather than a nonzero-exit failure.</summary>
    /// <returns>The direct local-deadline assertions.</returns>
    [Fact]
    public async Task RunningTaskDeadlineReturnsElapsedWithoutFailureAsync()
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The startup task double uses a POSIX script.");
        }

        using PlatformManifestTestWorkspace workspace = new();
        string started = Path.Combine(workspace.Root, "task-started");

        // Execute the installed shell: parallel forks can retain a newly written script's writable handle.
        (string? failingTask, bool deadlineElapsed) = await CompositionStartupTasks.RunAsync(
            [new CompositionStartupTask("sample", "verify", "/bin/sh", ["-c", ": > task-started\nsleep 60"]) { WorkingDirectory = workspace.Root }],
            DateTimeOffset.UtcNow.AddMilliseconds(500),
            TestContext.Current.CancellationToken).ConfigureAwait(true);

        File.Exists(started).ShouldBeTrue();
        failingTask.ShouldBeNull();
        deadlineElapsed.ShouldBeTrue();
    }

    /// <summary>Verifies a deadline that elapsed before a task starts is not reported as that task.</summary>
    /// <returns>The deadline assertion.</returns>
    [Fact]
    public async Task DeadlineBeforeTaskStartIsNotNamedAsync()
    {
        (string? failingTask, bool deadlineElapsed) = await CompositionStartupTasks.RunAsync(
            [new CompositionStartupTask("sample", "verify", "/missing", [])],
            DateTimeOffset.UtcNow.AddSeconds(-1),
            TestContext.Current.CancellationToken).ConfigureAwait(true);

        failingTask.ShouldBeNull();
        deadlineElapsed.ShouldBeTrue();
    }

    /// <summary>Verifies caller cancellation is not stored as a failed startup task.</summary>
    /// <returns>The cancellation assertion.</returns>
    [Fact]
    public async Task CallerCancellationIsNotAFailedStartupTaskAsync()
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The startup task double uses a POSIX script.");
        }

        string root = CompositionTestFiles.CreateDirectory();
        try
        {
            using CancellationTokenSource source = new();
            Task<(string? FailingTask, bool DeadlineElapsed)> running = CompositionStartupTasks.RunAsync(
                [new CompositionStartupTask("sample", "verify", "/bin/sh", ["-c", "sleep 30"]) { WorkingDirectory = root }],
                DateTimeOffset.UtcNow.AddMinutes(1),
                source.Token);
            await Task.Delay(TimeSpan.FromMilliseconds(200), TestContext.Current.CancellationToken).ConfigureAwait(true);
            await source.CancelAsync().ConfigureAwait(true);
            try
            {
                _ = await running.ConfigureAwait(true);
                Assert.Fail("Caller cancellation was reported as a task result.");
            }
            catch (OperationCanceledException)
            {
                // The caller token is rethrown after the process is killed.
            }
        }
        finally
        {
            CompositionTestFiles.Delete(root);
        }
    }

    /// <summary>Verifies time spent before the AppHost counts against the startup deadline.</summary>
    /// <returns>The clock assertion.</returns>
    [Fact]
    public async Task DeadlineStartsBeforePrerequisitesAsync()
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The fake Aspire CLI uses POSIX shell scripts.");
        }

        string root = CompositionTestFiles.CreateDirectory();
        try
        {
            string aspire = Path.Combine(root, "slow-aspire");
            CompositionTestFiles.WriteScript(
                aspire,
                "[ \"$#\" -eq 1 ] && [ \"$1\" = '--version' ] || exit 64\nsleep 20\necho '" + CompositionToolchainPins.AspireAppHostSdkVersion.Split('+')[0] + "+test-build'");
            CompositionEngine engine = new(Options(root, Path.Combine(root, "missing.dll")) with
            {
                AspireCommand = aspire,
                AspireProbeTimeout = TimeSpan.FromSeconds(5),
                ReadinessTimeout = TimeSpan.FromSeconds(1),
                DockerCommand = Path.Combine(root, "missing-docker"),
                DaprHome = Path.Combine(root, "missing-dapr"),
            });

            Stopwatch elapsed = Stopwatch.StartNew();
            CompositionStartResult result = await engine.StartAsync(PositiveManifest(), TestContext.Current.CancellationToken).ConfigureAwait(true);

            elapsed.Elapsed.ShouldBeLessThan(TimeSpan.FromSeconds(5));
            result.Result.Outcome.RuleId.ShouldBe("HXR021");
            result.Result.Diagnostics.ShouldNotContain(diagnostic => diagnostic.RuleId == "HXR010");
            result.Result.Diagnostics.Single().Message.ShouldContain("diagnostics='");
            result.RunId.ShouldBeNull();
            Directory.Exists(Path.Combine(root, "workspaces")).ShouldBeFalse();
        }
        finally
        {
            CompositionTestFiles.Delete(root);
        }
    }

    /// <summary>Verifies a preserved stream mirror keeps tokens and drops the payload when no log path is set.</summary>
    /// <returns>The mirror assertion.</returns>
    [Fact]
    public async Task PreservedStreamMirrorKeepsOnlyTokensAsync()
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The stream double uses a POSIX shell.");
        }

        string root = CompositionTestFiles.CreateDirectory();
        try
        {
            string preserved = Path.Combine(root, "preserved");
            _ = Directory.CreateDirectory(preserved);
            ProcessStartInfo start = new("/bin/sh")
            {
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                UseShellExecute = false,
            };
            start.ArgumentList.Add("-c");
            start.ArgumentList.Add("printf '%s\\n' 'secret-token-value'");
            using Process process = new() { StartInfo = start };
            TaskCompletionSource<bool> completed = new(TaskCreationOptions.RunContinuationsAsynchronously);
            process.OutputDataReceived += (_, args) =>
            {
                if (args.Data is null && !completed.TrySetResult(true))
                {
                    // The stream already completed.
                }
            };
            CompositionDiagnosticMirror.Attach(process, null, preserved);
            process.Start().ShouldBeTrue();
            process.BeginOutputReadLine();
            process.BeginErrorReadLine();
            await process.WaitForExitAsync(TestContext.Current.CancellationToken).ConfigureAwait(true);
            _ = await completed.Task.WaitAsync(TestContext.Current.CancellationToken).ConfigureAwait(true);
            string retained = await File.ReadAllTextAsync(Path.Combine(preserved, "observed.txt"), TestContext.Current.CancellationToken).ConfigureAwait(true);
            retained.ShouldBe("apphost.stdout.observed" + Environment.NewLine);
            retained.ShouldNotContain("secret-token-value");
        }
        finally
        {
            CompositionTestFiles.Delete(root);
        }
    }

    /// <summary>Verifies public debug reaches a ready AppHost for a v1 manifest and a v2 manifest, then down finds the run.</summary>
    /// <param name="kind">The manifest kind.</param>
    /// <returns>The debug assertion.</returns>
    [Theory]
    [InlineData("v1")]
    [InlineData("v2")]
    public async Task PublicDebugReachesReadyAndDownClearsStateAsync(string kind)
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The fake AppHost toolchain uses POSIX scripts.");
        }

        string root = CompositionTestFiles.CreateDirectory();
        try
        {
            string manifest;
            CompositionEngineOptions options;
            if (kind == "v1")
            {
                manifest = CompositionTestFiles.CopyExecutableManifest(ExecutableManifest(), root);
                string appHost = await CompositionTestFiles.BuildFakeAppHostAsync(root, "ready", TestContext.Current.CancellationToken).ConfigureAwait(true);
                options = Options(root, appHost);
            }
            else
            {
                File.Copy(Path.Combine(RepositoryRoot(), "Hexalith.Builds.slnx"), Path.Combine(root, "Hexalith.Builds.slnx"));
                await File.WriteAllTextAsync(Path.Combine(root, "README.md"), "not executed", TestContext.Current.CancellationToken).ConfigureAwait(true);
                string declaration = await File.ReadAllTextAsync(Path.Combine(RepositoryRoot(), "test", "fixtures", "module", "platform", "valid.json"), TestContext.Current.CancellationToken).ConfigureAwait(true);
                declaration = declaration.Replace("\"scope\": \"per-start-verify\"", "\"scope\": \"recovery\"", StringComparison.Ordinal);
                manifest = Path.Combine(root, "manifest.json");
                await File.WriteAllTextAsync(manifest, declaration, TestContext.Current.CancellationToken).ConfigureAwait(true);
                string appHost = await CompositionTestFiles.BuildFakeAppHostAsync(root, "ready", TestContext.Current.CancellationToken).ConfigureAwait(true);
                options = Options(root, appHost) with
                {
                    SourceMapping = Mapping(root),
                    PlatformModelBuildOverride = (_, _, _) => Task.FromResult(appHost),
                };
            }

            StringWriter output = new();
            await using (output.ConfigureAwait(true))
            {
                int exitCode = await ModuleCommandApplication.InvokeAsync(
                    ["debug", "--manifest", manifest, "--output", "json"],
                    output,
                    TextWriter.Null,
                    TestContext.Current.CancellationToken,
                    typeof(ModuleCommandApplication).Assembly.Location,
                    options).ConfigureAwait(true);
                exitCode.ShouldBe((int)ToolExitCode.Success, output.ToString());
                using JsonDocument document = JsonDocument.Parse(output.ToString());
                document.RootElement.GetProperty("diagnostics").EnumerateArray().ShouldContain(diagnostic =>
                    diagnostic.GetProperty("message").GetString()!.Contains("process id '4242'", StringComparison.Ordinal));
                string runId = document.RootElement.GetProperty("runId").GetString()!;
                CompositionEngine engine = new(options);
                CompositionRunState? state = await engine.StateStore.TryReadAsync(runId, TestContext.Current.CancellationToken).ConfigureAwait(true);
                _ = state.ShouldNotBeNull();
                state.Status.ShouldBe(CompositionRunStatus.Ready);

                StringWriter downOutput = new();
                await using (downOutput.ConfigureAwait(true))
                {
                    int down = await ModuleCommandApplication.InvokeAsync(
                        ["down", "--manifest", manifest, "--run-id", runId, "--output", "json"],
                        downOutput,
                        TextWriter.Null,
                        TestContext.Current.CancellationToken,
                        typeof(ModuleCommandApplication).Assembly.Location,
                        options).ConfigureAwait(true);
                    down.ShouldBe((int)ToolExitCode.Success, downOutput.ToString());
                }

                (await engine.StateStore.TryReadAsync(runId, TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldBeNull();
            }
        }
        finally
        {
            CompositionTestFiles.Delete(root);
        }
    }

    /// <summary>Verifies down stops only the tagged run and leaves an unknown run untouched.</summary>
    /// <returns>The teardown assertion.</returns>
    [Fact]
    public async Task DownStopsOnlyTaggedResourcesAsync()
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("Process tagging uses the POSIX environment block.");
        }

        string root = CompositionTestFiles.CreateDirectory();
        const string foreignRun = "fedcba9876543210fedcba9876543210";
        const string unknownRun = "00112233445566778899aabbccddeeff";
        using Process foreign = StartTagged(foreignRun);
        using Process untagged = Process.Start(new ProcessStartInfo("sleep", "120") { UseShellExecute = false })!;
        using Process tagged = StartTagged(CompositionTestFiles.RunId);
        try
        {
            CompositionEngine engine = new(Options(root, Path.Combine(root, "missing.dll")) with
            {
                DockerCommand = CompositionTestFiles.CreateStubDocker(root),
            });
            await engine.StateStore.WriteAsync(
                new CompositionRunState(CompositionRunState.SupportedSchema, CompositionTestFiles.RunId, CompositionRunStatus.Ready, "A", Path.Combine(root, "workspaces", CompositionTestFiles.RunId), null, null, null, DateTimeOffset.UnixEpoch),
                TestContext.Current.CancellationToken).ConfigureAwait(true);

            CompositionDownResult unknown = await engine.DownAsync(unknownRun, TestContext.Current.CancellationToken).ConfigureAwait(true);
            unknown.Result.Outcome.ExitCode.ShouldBe(ToolExitCode.Success);
            foreign.HasExited.ShouldBeFalse();
            untagged.HasExited.ShouldBeFalse();
            tagged.HasExited.ShouldBeFalse();

            CompositionDownResult down = await engine.DownAsync(CompositionTestFiles.RunId, TestContext.Current.CancellationToken).ConfigureAwait(true);
            down.Result.Outcome.ExitCode.ShouldBe(ToolExitCode.Success);
            tagged.HasExited.ShouldBeTrue();
            foreign.HasExited.ShouldBeFalse();
            untagged.HasExited.ShouldBeFalse();
        }
        finally
        {
            Kill(foreign);
            Kill(untagged);
            Kill(tagged);
            CompositionTestFiles.Delete(root);
        }
    }

    /// <summary>Verifies partial debug metadata names each project missing its launcher id.</summary>
    /// <param name="mode">The missing or partial metadata fixture.</param>
    /// <returns>The debug diagnostics assertions.</returns>
    [Theory]
    [InlineData("ready-no-pid")]
    [InlineData("ready-partial-pid")]
    public async Task DebugNamesProjectsWithoutLauncherIdsAsync(string mode)
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The fake AppHost uses POSIX tools.");
        }

        string root = CompositionTestFiles.CreateDirectory();
        try
        {
            string appHost = await CompositionTestFiles.BuildFakeAppHostAsync(root, mode, TestContext.Current.CancellationToken).ConfigureAwait(true);
            CompositionEngine engine = new(Options(root, appHost) with { DebugAttach = true });
            CompositionStartResult result = await engine.StartAsync(ExecutableManifest(), TestContext.Current.CancellationToken).ConfigureAwait(true);
            try
            {
                result.IsReady.ShouldBeTrue();
                result.Result.Diagnostics.ShouldContain(diagnostic => diagnostic.Field == "worker" && diagnostic.Message.Contains("launcher process id is unavailable", StringComparison.Ordinal));
                if (mode == "ready-partial-pid")
                {
                    result.Result.Diagnostics.ShouldContain(diagnostic => diagnostic.Field == "eventstore" && diagnostic.Message.Contains("launcher process id '4242'", StringComparison.Ordinal));
                }
            }
            finally
            {
                if (result.Session is not null)
                {
                    _ = await engine.DownAsync(result.Session, TestContext.Current.CancellationToken).ConfigureAwait(true);
                }
            }
        }
        finally
        {
            CompositionTestFiles.Delete(root);
        }
    }

    /// <summary>Verifies model building and preflight are stopped by the original startup deadline.</summary>
    /// <param name="stage">The delayed startup stage.</param>
    /// <returns>The deadline assertions.</returns>
    [Theory]
    [InlineData("model")]
    [InlineData("preflight")]
    public async Task PlatformPreparationUsesRemainingDeadlineAsync(string stage)
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The fake AppHost uses POSIX tools.");
        }

        using PlatformManifestTestWorkspace workspace = new();
        string appHost = await CompositionTestFiles.BuildFakeAppHostAsync(workspace.Root, "slow-preflight", TestContext.Current.CancellationToken).ConfigureAwait(true);
        CompositionEngine engine = new(Options(workspace.Root, appHost) with
        {
            SourceMapping = Mapping(workspace.Root),
            ReadinessTimeout = TimeSpan.FromSeconds(8),
            PlatformModelBuildOverride = async (_, _, token) =>
            {
                if (stage == "model")
                {
                    await Task.Delay(TimeSpan.FromSeconds(30), token).ConfigureAwait(false);
                }

                return appHost;
            },
        });
        Stopwatch elapsed = Stopwatch.StartNew();
        CompositionStartResult result = await engine.StartAsync(workspace.Save(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        elapsed.Elapsed.ShouldBeLessThan(TimeSpan.FromSeconds(16));
        result.IsReady.ShouldBeFalse();
        result.Result.Outcome.RuleId.ShouldBe("HXR021");
        result.Result.Diagnostics.ShouldContain(diagnostic => diagnostic.Message.Contains("diagnostics='", StringComparison.Ordinal));
        Directory.Exists(Path.Combine(workspace.Root, "workspaces", result.RunId!)).ShouldBeFalse();
    }

    /// <summary>Selected startup cancellation during model preparation preserves timeout diagnostics.</summary>
    /// <returns>The startup classification, summary and absence of a test child assertions.</returns>
    [Fact]
    public async Task SelectedStartupTokenExpiresDuringModelBuildAndPreservesSummaryAsync()
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The fake AppHost uses POSIX tools.");
        }

        using PlatformManifestTestWorkspace workspace = new();
        workspace.Change("modules.0.tests", "[{\"name\":\"verify\",\"executor\":\"python3\",\"entry\":\"runner.py\",\"reportFormat\":\"trx\",\"executionTimeoutSeconds\":120,\"stopTimeoutSeconds\":5,\"mode\":\"source\"}]");
        await File.WriteAllTextAsync(Path.Combine(workspace.Root, "runner.py"), "raise AssertionError('No test child may run')", TestContext.Current.CancellationToken).ConfigureAwait(true);
        string manifest = workspace.Save();
        ModuleTestSelection selected = ModuleTestSelection.Select(PlatformManifestValidator.Validate([manifest], TestContext.Current.CancellationToken).Declarations!, "verify", manifest, DateTimeOffset.UtcNow).ShouldNotBeNull();
        string appHost = await CompositionTestFiles.BuildFakeAppHostAsync(workspace.Root, "ready", TestContext.Current.CancellationToken).ConfigureAwait(true);
        using CancellationTokenSource startup = CancellationTokenSource.CreateLinkedTokenSource(TestContext.Current.CancellationToken);
        bool modelStarted = false;
        CompositionEngine engine = new(Options(workspace.Root, appHost) with
        {
            SourceMapping = Mapping(workspace.Root),
            SelectedTest = selected,
            ReadinessTimeout = TimeSpan.FromSeconds(600),
            SelectedExecutionOwnerToken = TestContext.Current.CancellationToken,
            PlatformModelBuildOverride = async (_, _, token) =>
            {
                modelStarted = true;
                startup.CancelAfter(TimeSpan.FromMilliseconds(100));
                await Task.Delay(TimeSpan.FromSeconds(30), token).ConfigureAwait(false);
                return appHost;
            },
        });
        Stopwatch elapsed = Stopwatch.StartNew();
        CompositionStartResult result = await engine.StartAsync(manifest, startup.Token).ConfigureAwait(true);
        modelStarted.ShouldBeTrue(string.Join(" | ", result.Result.Diagnostics.Select(diagnostic => diagnostic.Message)));
        startup.IsCancellationRequested.ShouldBeTrue();
        TestContext.Current.CancellationToken.IsCancellationRequested.ShouldBeFalse();
        elapsed.Elapsed.ShouldBeLessThan(TimeSpan.FromSeconds(8));
        result.Session.ShouldBeNull();
        result.Result.Outcome.RuleId.ShouldBe("HXR021");
        result.Result.Diagnostics.ShouldNotContain(diagnostic => diagnostic.RuleId == "HXC130");
        result.Result.Diagnostics.ShouldContain(diagnostic => diagnostic.Message.Contains("diagnostics='", StringComparison.Ordinal));
        string runId = result.RunId.ShouldNotBeNull();
        (await engine.StateStore.TryReadAsync(runId, TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldBeNull();
        string diagnosticsPath = Path.Combine(engine.StateStore.Directory, "diagnostics", runId);
        using JsonDocument summary = JsonDocument.Parse(await File.ReadAllTextAsync(Path.Combine(diagnosticsPath, "summary.json"), TestContext.Current.CancellationToken).ConfigureAwait(true));
        summary.RootElement.GetProperty("durationSeconds").GetDouble().ShouldBeGreaterThan(0);
        summary.RootElement.GetProperty("effectiveDeadlineSeconds").GetDouble().ShouldBe(600);
        JsonElement terminal = CleanedStartupResult(diagnosticsPath, runId, selected, "startup-timeout", 600);
        terminal.GetProperty("terminal").GetProperty("recordedAt").GetDateTimeOffset().ShouldBeLessThan(selected.RequestedAtUtc.AddSeconds(600));
        Directory.Exists(Path.Combine(workspace.Root, "workspaces", runId)).ShouldBeFalse();
        engine.StateStore.Claims.ClaimedPorts().ShouldBeEmpty();
    }

    /// <summary>Verifies task selection retains executable validation causes if a path cannot be resolved.</summary>
    /// <param name="executable">The invalid executable declaration.</param>
    /// <param name="rule">The expected executable-path rule.</param>
    /// <returns>The selected task assertions.</returns>
    [Theory]
    [InlineData("tools/missing.sh", "HXM005")]
    [InlineData("../invalid.sh", "HXM004")]
    public async Task StartupTaskExecutableCauseIsPreservedAsync(string executable, string rule)
    {
        string root = CompositionTestFiles.CreateDirectory();
        try
        {
            PlatformModuleDeclaration declaration = Declaration(JsonSerializer.Serialize(new
            {
                identity = new { moduleId = "sample" },
                lifecycle = new { tasks = new[] { new { name = "verify", scope = "per-start-verify", executable } } },
            }));
            CompositionStartupTask selected = CompositionStartupTasks.Select(Path.Combine(root, "module.json"), [declaration]).Single();
            selected.ExecutableError.ShouldNotBeNull().ShouldContain(rule);
            (string? failingTask, bool deadlineElapsed) = await CompositionStartupTasks.RunAsync([selected], DateTimeOffset.UtcNow.AddSeconds(5), TestContext.Current.CancellationToken).ConfigureAwait(true);
            failingTask.ShouldBe("sample/verify");
            deadlineElapsed.ShouldBeFalse();
        }
        finally
        {
            CompositionTestFiles.Delete(root);
        }
    }

    /// <summary>Verifies v1 descriptor child execution shares the original startup deadline.</summary>
    /// <returns>The descriptor deadline assertions.</returns>
    [Fact]
    public async Task DescriptorLoadingUsesRemainingDeadlineAsync()
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The fake AppHost uses POSIX tools.");
        }

        string root = CompositionTestFiles.CreateDirectory();
        try
        {
            string appHost = await CompositionTestFiles.BuildFakeAppHostAsync(root, "slow-descriptor", TestContext.Current.CancellationToken).ConfigureAwait(true);
            CompositionEngine engine = new(Options(root, appHost) with
            {
                DescriptorChildEntryAssemblyPath = appHost,
                ReadinessTimeout = TimeSpan.FromSeconds(2),
            });
            Stopwatch elapsed = Stopwatch.StartNew();
            CompositionStartResult result = await engine.StartAsync(ExecutableManifest(), TestContext.Current.CancellationToken).ConfigureAwait(true);
            elapsed.Elapsed.ShouldBeLessThan(TimeSpan.FromSeconds(8));
            result.Result.Outcome.RuleId.ShouldBe("HXR021");
            result.RunId.ShouldBeNull();
        }
        finally
        {
            CompositionTestFiles.Delete(root);
        }
    }

    /// <summary>The parent translates genuine child conflicts and refuses malformed blocking owners.</summary>
    /// <param name="validOwner">Whether the child reported an actual managed owner identity.</param>
    /// <returns>The startup refusal and claim cleanup assertions.</returns>
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task ParentStartupTranslatesExclusiveClaimFailuresAsync(bool validOwner)
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The fake AppHost toolchain uses POSIX scripts.");
        }

        string root = CompositionTestFiles.CreateDirectory();
        try
        {
            string appHost = await CompositionTestFiles.BuildFakeAppHostAsync(root, validOwner ? "claim-conflict" : "claim-conflict-invalid", TestContext.Current.CancellationToken).ConfigureAwait(true);
            CompositionEngine engine = new(Options(root, appHost));
            CompositionStartResult started = await engine.StartAsync(ExecutableManifest(), TestContext.Current.CancellationToken).ConfigureAwait(true);
            started.Session.ShouldBeNull();
            started.Result.Diagnostics.ShouldContain(diagnostic => diagnostic.RuleId == (validOwner ? "HXR031" : "HXR022"));
            if (validOwner)
            {
                started.Result.Diagnostics.ShouldContain(diagnostic => diagnostic.Message.Contains(new string('f', 32), StringComparison.Ordinal));
            }

            engine.StateStore.Claims.ClaimedPorts().ShouldBeEmpty();
        }
        finally
        {
            CompositionTestFiles.Delete(root);
        }
    }

    private static JsonElement CleanedStartupResult(string diagnosticsPath, string runId, ModuleTestSelection selected, string cause, int effectiveSeconds, bool declaredOverride = false)
    {
        TestEnvironmentContractReadResult terminal = TestEnvironmentContractReader.ReadResult(Path.Combine(diagnosticsPath, "test-result.json"), TestContext.Current.CancellationToken);
        terminal.IsValid.ShouldBeTrue(string.Join(",", terminal.Diagnostics.Select(diagnostic => diagnostic.RuleId + ":" + diagnostic.Field)));
        JsonElement document = terminal.Document!.Value;
        document.GetProperty("bindings").GetProperty("run").GetProperty("runId").GetString().ShouldBe(runId);
        document.GetProperty("terminal").GetProperty("outcome").GetString().ShouldBe("failed");
        document.GetProperty("terminal").GetProperty("cause").GetString().ShouldBe(cause);
        document.GetProperty("cleanup").GetProperty("disposition").GetString().ShouldBe("complete");
        document.GetProperty("cleanup").GetProperty("leftoverResourceIds").GetArrayLength().ShouldBe(0);
        JsonElement startup = document.GetProperty("bindings").GetProperty("deadlines").GetProperty("startup");
        startup.GetProperty("originAt").GetDateTimeOffset().ShouldBe(selected.RequestedAtUtc);
        startup.GetProperty("effectiveSeconds").GetInt32().ShouldBe(effectiveSeconds);
        startup.GetProperty("expiresAt").GetDateTimeOffset().ShouldBe(selected.RequestedAtUtc.AddSeconds(effectiveSeconds));
        startup.GetProperty("override").GetProperty("state").GetString().ShouldBe(declaredOverride ? "declared" : "not-overridden");
        double duration = startup.GetProperty("actualDurationSeconds").GetDouble();
        duration.ShouldBeGreaterThan(0);
        using JsonDocument owner = JsonDocument.Parse(File.ReadAllText(Path.Combine(diagnosticsPath, "owner.json")));
        owner.RootElement.GetProperty("startupDurationSeconds").GetDouble().ShouldBe(duration);
        using JsonDocument summary = JsonDocument.Parse(File.ReadAllText(Path.Combine(diagnosticsPath, "summary.json")));
        summary.RootElement.GetProperty("durationSeconds").GetDouble().ShouldBe(duration);
        document.GetProperty("bindings").GetProperty("deadlines").GetProperty("execution").GetProperty("state").GetString().ShouldBe("not-yet-populated");
        return document;
    }

    private static PlatformModuleDeclaration Declaration(string json) =>
        new("fixture.json", JsonSerializer.Deserialize<JsonElement>(json));

    private static CompositionEngineOptions Options(string root, string appHost) =>
        new(appHost, typeof(ModuleCommandApplication).Assembly.Location)
        {
            AspireCommand = CompositionTestFiles.CreateAspire(root),
            AspirePackagesRoot = CompositionTestFiles.CreateAspirePackages(root).Root,
            DaprHome = CompositionTestFiles.CreateDaprHome(root, CompositionToolchainPins.DaprCliVersion, CompositionToolchainPins.DaprRuntimeVersion),
            DockerCommand = CompositionTestFiles.CreateStubDocker(root),
            StateDirectory = Path.Combine(root, "state"),
            WorkspaceRoot = Path.Combine(root, "workspaces"),
            ReadinessTimeout = TimeSpan.FromSeconds(60),
            StopTimeout = TimeSpan.FromSeconds(5),
        };

    private static SourceMapping Mapping(string root) =>
        CompositionTestFiles.CreatePlatformMapping(root);

    private static Process StartTagged(string runId)
    {
        ProcessStartInfo start = new("sleep", "120") { UseShellExecute = false };
        start.Environment[CompositionEnvironment.RunId] = runId;
        return Process.Start(start)!;
    }

    private static void Kill(Process process)
    {
        try
        {
            if (!process.HasExited)
            {
                process.Kill();
            }
        }
        catch (InvalidOperationException)
        {
            // The process already exited.
        }
    }

    private static string ExecutableManifest() =>
        Path.Combine(RepositoryRoot(), "test", "fixtures", "module", "executable", "hexalith.module-manifest.v1.json");

    private static string PositiveManifest() =>
        Path.Combine(RepositoryRoot(), "test", "fixtures", "module", "positive", "hexalith.module-manifest.v1.json");

    private static string RepositoryRoot()
    {
        DirectoryInfo? directory = new(AppContext.BaseDirectory);
        while (directory is not null)
        {
            if (File.Exists(Path.Combine(directory.FullName, "Hexalith.Builds.slnx")))
            {
                return directory.FullName;
            }

            directory = directory.Parent;
        }

        throw new InvalidOperationException("Could not locate the Hexalith.Builds repository root.");
    }

    private static async Task<(CompositionEngineOptions Options, string Manifest)> SelectedEngineOptionsAsync(PlatformManifestTestWorkspace workspace)
    {
        (ModuleTestSelection selected, _) = LocalRunLifecycleFixture.Create(workspace);
        string manifest = workspace.Save();
        CompositionRunPlan plan = await TestEnvironmentProvisioningFixture.PrepareAsync(CompositionTestFiles.CreatePlan(workspace.Root) with { SelectedTest = selected }, manifest, workspace.Root).ConfigureAwait(true);
        return (LocalRunLifecycleFixture.Options(workspace.Root, selected) with { SourceMapping = plan.SourceMapping }, manifest);
    }
}
