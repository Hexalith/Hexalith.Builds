// <copyright file="StartupCoordinationTests.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.ModuleTool.Tests;

using System.Diagnostics;
using System.Text.Json;
using System.Text.Json.Nodes;

using Hexalith.Builds.ModuleTool.Cli;
using Hexalith.Builds.ModuleTool.Tests.Workspace;
using Hexalith.Builds.Tooling.Diagnostics;
using Hexalith.Builds.Tooling.Runtime;
using Hexalith.Builds.Tooling.TestEnvironment;
using Hexalith.Builds.Tooling.Workspace;

using Shouldly;

using Xunit;

/// <summary>Verifies one startup clock, authoritative dependency tasks, and post-task readiness.</summary>
// Finite startup assertions must not compete with independent SDK/process fixtures.
[Collection(nameof(PlatformManifestTestGrouping))]
public sealed class StartupCoordinationTests
{
    /// <summary>Discovers the largest complete-graph override while probing the verified root before mapping.</summary>
    /// <returns>The requested-at and deadline assertions.</returns>
    [Fact]
    public async Task CompleteSelectorDiscoversTransitiveDeadlineInRootProbeAsync()
    {
        using WorkspaceGitFixture fixture = await CompleteEnvironmentFixture.CreateGitAsync().ConfigureAwait(true);
        (string manifest, _, _) = await CompleteEnvironmentFixture.PopulateGitAsync(fixture, package: false).ConfigureAwait(true);
        DateTimeOffset requestedAt = DateTimeOffset.UtcNow;
        using CompositionStartupRequest request = new(requestedAt, TimeSpan.FromSeconds(60), TestContext.Current.CancellationToken);

        await request.ConfigureAsync(manifest, WorkspaceMode.Source, null).ConfigureAwait(true);

        request.RequestedAt.ShouldBe(requestedAt);
        request.Deadline.TimeoutSeconds.ShouldBe(120);
        request.Deadline.ModuleId.ShouldBe("conversations");
        request.Deadline.Justification.ShouldBe("Conversations fixture startup");
        request.Deadline.IsOverride.ShouldBeTrue();
    }

    /// <summary>Probes aligned direct Projects owners despite source warnings and leaves missing references uninitialized.</summary>
    /// <returns>The cold startup deadline and checkout assertions.</returns>
    [Fact]
    public async Task ProjectsRootProbeDiscoversDirectOwnerDeadlineWithoutInitializationAsync()
    {
        using WorkspaceGitFixture fixture = await CompleteEnvironmentFixture.CreateGitAsync().ConfigureAwait(true);
        _ = await CompleteEnvironmentFixture.PopulateGitAsync(fixture, package: false).ConfigureAwait(true);
        string root = fixture.Checkout;
        _ = await WorkspaceGitFixture.RunGitAsync(root, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "--", "references/Hexalith.Builds", "references/Hexalith.Platform").ConfigureAwait(true);
        foreach (string owner in new[] { "eventstore", "tenants", "memories", "parties", "folders", "conversations" })
        {
            string origin = Path.Combine(fixture.Directory, "owner-" + owner);
            string reference = "references/" + CompositionDeclarationClosure.Repository(owner);
            _ = await WorkspaceGitFixture.RunGitAsync(root, "-c", "protocol.file.allow=always", "submodule", "add", new Uri(origin).AbsoluteUri, reference).ConfigureAwait(true);
        }

        CancellationToken token = TestContext.Current.CancellationToken;
        string manifest = CompleteEnvironmentFixture.WriteManifest(root, "projects", ["parties", "folders", "conversations"]);
        _ = await WorkspaceGitFixture.RunGitAsync(root, "add", "--", Path.GetRelativePath(root, manifest)).ConfigureAwait(true);
        _ = await WorkspaceGitFixture.RunGitAsync(root, "-c", "user.name=Workspace Test", "-c", "user.email=workspace@example.invalid", "commit", "-m", "select Projects source owners").ConfigureAwait(true);
        await File.WriteAllTextAsync(Path.Combine(root, "references", "Hexalith.Platform", "source-warning.txt"), "Nonfatal source warning.", token).ConfigureAwait(true);
        string unrelated = Path.Combine(root, "references", "Hexalith.Dep");
        SubmoduleInitializer.IsInitialized(unrelated).ShouldBeFalse();
        DateTimeOffset requestedAt = DateTimeOffset.UtcNow;
        using CompositionStartupRequest request = new(requestedAt, TimeSpan.FromSeconds(60), token);

        await request.ConfigureAsync(manifest, WorkspaceMode.Source, null).ConfigureAwait(true);

        request.RequestedAt.ShouldBe(requestedAt);
        request.Deadline.TimeoutSeconds.ShouldBe(120);
        request.Deadline.ModuleId.ShouldBe("conversations");
        request.Deadline.IsOverride.ShouldBeTrue();
        SubmoduleInitializer.IsInitialized(unrelated).ShouldBeFalse();

        _ = await WorkspaceGitFixture.RunGitAsync(root, "submodule", "deinit", "--", "references/Hexalith.Conversations").ConfigureAwait(true);
        string conversations = Path.Combine(root, "references", "Hexalith.Conversations");
        SubmoduleInitializer.IsInitialized(conversations).ShouldBeFalse();
        using CompositionStartupRequest missing = new(requestedAt, TimeSpan.FromSeconds(60), token);
        await missing.ConfigureAsync(manifest, WorkspaceMode.Source, null).ConfigureAwait(true);
        missing.Deadline.TimeoutSeconds.ShouldBe(60);
        SubmoduleInitializer.IsInitialized(conversations).ShouldBeFalse();
    }

    /// <summary>Cancellation before recorded-reference restoration never issues a working-tree suite.</summary>
    /// <returns>The stale-binding nonissuance assertions.</returns>
    [Fact]
    public async Task ReviewCancelledDirectReferenceDoesNotIssueStaleSuiteAsync()
    {
        using PlatformManifestTestWorkspace workspace = new();
        (ModuleTestSelection stale, _) = LocalRunLifecycleFixture.Create(workspace);
        using CancellationTokenSource owner = CancellationTokenSource.CreateLinkedTokenSource(TestContext.Current.CancellationToken);
        bool resolving = false;
        CompositionEngineOptions options = LocalRunLifecycleFixture.Options(workspace.Root, stale) with
        {
            RootManifestCheckOverride = (_, _) => Task.FromResult(false),
            MappingResolverOverride = async (_, _, token) =>
            {
                resolving = true;
                await owner.CancelAsync().ConfigureAwait(false);
                token.ThrowIfCancellationRequested();
                throw new InvalidOperationException("Unreachable reference restoration.");
            },
        };
        StringWriter output = new();
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable lifetime = output.ConfigureAwait(true);
        int exit = await ModuleCommandExecutionService.ExecuteAsync(ModuleInvocationCommand.Test, workspace.Save(), "verify", null, null, ToolOutputFormat.Json, output, owner.Token, "child.dll", compositionOptions: options).ConfigureAwait(true);
        exit.ShouldBe((int)ToolExitCode.Cancelled);
        resolving.ShouldBeTrue();
        Directory.Exists(options.StateDirectory).ShouldBeFalse();
        Directory.Exists(options.WorkspaceRoot).ShouldBeFalse();
    }

    /// <summary>Failed cancellation recording remains cancellation with a fixed independent diagnostic.</summary>
    /// <returns>The cancellation and recording-failure assertions.</returns>
    [Fact]
    public async Task ReviewUnwritableCancellationStatePreservesCancellationAsync()
    {
        using PlatformManifestTestWorkspace workspace = new();
        (ModuleTestSelection selected, _) = LocalRunLifecycleFixture.Create(workspace);
        using CancellationTokenSource owner = CancellationTokenSource.CreateLinkedTokenSource(TestContext.Current.CancellationToken);
        string state = Path.Combine(workspace.Root, "blocked-state");
        await File.WriteAllTextAsync(state, "private-recording-detail", TestContext.Current.CancellationToken).ConfigureAwait(true);
        CompositionEngineOptions options = LocalRunLifecycleFixture.Options(workspace.Root, selected) with
        {
            StateDirectory = state,
            RootManifestCheckOverride = (_, _) => Task.FromResult(true),
            MappingResolverOverride = async (_, _, token) =>
            {
                await owner.CancelAsync().ConfigureAwait(false);
                token.ThrowIfCancellationRequested();
                throw new InvalidOperationException("Unreachable mapping.");
            },
        };
        StringWriter output = new();
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable lifetime = output.ConfigureAwait(true);
        int exit = await ModuleCommandExecutionService.ExecuteAsync(ModuleInvocationCommand.Test, workspace.Save(), "verify", null, null, ToolOutputFormat.Json, output, owner.Token, "child.dll", compositionOptions: options).ConfigureAwait(true);
        exit.ShouldBe((int)ToolExitCode.Cancelled, output.ToString());
        using JsonDocument result = JsonDocument.Parse(output.ToString());
        result.RootElement.GetProperty("status").GetString().ShouldBe("cancelled");
        string?[] rules = [.. result.RootElement.GetProperty("diagnostics").EnumerateArray().Select(diagnostic => diagnostic.GetProperty("ruleId").GetString())];
        rules.ShouldContain("HXC130");
        rules.ShouldContain("HXT008");
        output.ToString().ShouldNotContain("private-recording-detail");
    }

    /// <summary>Owner cancellation during mapping produces the same original startup binding as other partial startups.</summary>
    /// <returns>The observed cancellation, duration and unissued-work assertions.</returns>
    [Fact]
    public async Task SetupCancellationRecordsOriginalStartupAndUnissuedWorkAsync()
    {
        using PlatformManifestTestWorkspace workspace = new();
        (ModuleTestSelection selected, _) = LocalRunLifecycleFixture.Create(workspace);
        using CancellationTokenSource owner = CancellationTokenSource.CreateLinkedTokenSource(TestContext.Current.CancellationToken);
        CompositionEngineOptions options = LocalRunLifecycleFixture.Options(workspace.Root, selected) with
        {
            SourceMapping = null,
            RootManifestCheckOverride = (_, _) => Task.FromResult(true),
            MappingResolverOverride = async (_, _, token) =>
            {
                owner.CancelAfter(TimeSpan.FromMilliseconds(100));
                await Task.Delay(TimeSpan.FromSeconds(30), token).ConfigureAwait(false);
                throw new InvalidOperationException("Mapping must observe owner cancellation.");
            },
        };
        StringWriter output = new();
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable lifetime = output.ConfigureAwait(true);
        int exit = await ModuleCommandExecutionService.ExecuteAsync(ModuleInvocationCommand.Test, workspace.Save(), "verify", null, null, ToolOutputFormat.Json, output, owner.Token, "child.dll", compositionOptions: options).ConfigureAwait(true);
        exit.ShouldBe((int)ToolExitCode.Cancelled, output.ToString());
        string resultPath = Directory.GetFiles(options.StateDirectory, "test-result.json", SearchOption.AllDirectories).Single();
        TestEnvironmentContractReadResult result = TestEnvironmentContractReader.ReadResult(resultPath, TestContext.Current.CancellationToken);
        result.IsValid.ShouldBeTrue();
        JsonElement document = result.Document!.Value;
        document.GetProperty("terminal").GetProperty("cause").GetString().ShouldBe("run-cancelled");
        document.GetProperty("bindings").GetProperty("deadlines").GetProperty("startup").GetProperty("actualDurationSeconds").GetDouble().ShouldBeGreaterThanOrEqualTo(0.09);
        document.GetProperty("termination").GetProperty("ownedWork").EnumerateArray().ShouldAllBe(item => item.GetProperty("status").GetString() == "not-applicable");
        document.GetProperty("termination").GetProperty("environmentAccess")[0].GetProperty("status").GetString().ShouldBe("not-applicable");
    }

    /// <summary>Verifies a short active override cannot cancel discovery of the larger selected dependency override.</summary>
    /// <returns>The original-clock and live-token assertions.</returns>
    [Fact]
    public async Task DependencyDeadlineIsDiscoveredBeforeShortActiveOverrideIsArmedAsync()
    {
        using PlatformManifestTestWorkspace workspace = new();
        workspace.Change("modules.0.lifecycle.tasks", "[]");
        workspace.Change("modules.0.identity.moduleId", "\"mcpcli\"");
        workspace.Change("modules.0.identity.dependencies", "[\"memories\"]");
        workspace.Change("modules.0.lifecycle.startup.override", "{\"timeoutSeconds\":0.05,\"justification\":\"short active verification\"}");
        SourceMapping mapping = CompositionTestFiles.CreatePlatformMapping(workspace.Root);
        SetDependencyStartup(mapping, 15, null);
        DateTimeOffset requestedAt = DateTimeOffset.UtcNow;
        using CompositionStartupRequest request = new(requestedAt, TimeSpan.FromSeconds(5), TestContext.Current.CancellationToken);
        await request.ConfigureAsync(workspace.Save(), WorkspaceMode.Source, null, async (_, _, token) =>
        {
            await Task.Delay(TimeSpan.FromMilliseconds(200), token).ConfigureAwait(false);
            return mapping;
        }).ConfigureAwait(true);

        (DateTimeOffset.UtcNow - requestedAt).ShouldBeGreaterThan(TimeSpan.FromMilliseconds(50));
        request.RequestedAt.ShouldBe(requestedAt);
        request.Deadline.TimeoutSeconds.ShouldBe(15);
        request.Deadline.ModuleId.ShouldBe("memories");
        request.Deadline.IsOverride.ShouldBeTrue();
        request.Token.IsCancellationRequested.ShouldBeFalse();
        await Task.Delay(TimeSpan.FromMilliseconds(100), request.Token).ConfigureAwait(true);
    }

    /// <summary>Verifies expensive mapping uses the validated effective bound after metadata discovery.</summary>
    /// <returns>The selected-deadline cancellation assertions.</returns>
    [Fact]
    public async Task ShortSelectedDeadlineStillBoundsSourceMappingAsync()
    {
        SkipWindows();
        using PlatformManifestTestWorkspace workspace = new();
        workspace.Change("modules.0.lifecycle.tasks", "[]");
        workspace.Change("modules.0.lifecycle.startup.override", "{\"timeoutSeconds\":0.5,\"justification\":\"bounded mapping\"}");
        SourceMapping mapping = CompositionTestFiles.CreatePlatformMapping(workspace.Root);
        bool mappingCancelled = false;
        CompositionEngineOptions options = Options(workspace.Root, "unused.dll") with
        {
            SourceMapping = mapping,
            RootManifestCheckOverride = (_, _) => Task.FromResult(true),
            MappingResolverOverride = async (_, _, token) =>
            {
                try
                {
                    await Task.Delay(TimeSpan.FromSeconds(30), token).ConfigureAwait(false);
                    return mapping;
                }
                catch (OperationCanceledException)
                {
                    mappingCancelled = true;
                    throw;
                }
            },
        };
        StringWriter output = new();
        await using (output.ConfigureAwait(true))
        {
            int exit = await ModuleCommandApplication.InvokeAsync(["run", "--manifest", workspace.Save(), "--output", "json"], output, TextWriter.Null, TestContext.Current.CancellationToken, typeof(ModuleCommandApplication).Assembly.Location, options).ConfigureAwait(true);
            exit.ShouldBe((int)ToolExitCode.TopologyOrLifecycle, output.ToString());
            mappingCancelled.ShouldBeTrue();
            output.ToString().ShouldContain("HXR021");
            using JsonDocument formatted = JsonDocument.Parse(output.ToString());
            formatted.RootElement.GetProperty("diagnostics").EnumerateArray().ShouldContain(diagnostic => diagnostic.GetProperty("message").GetString()!.Contains("deadline='0.5s'", StringComparison.Ordinal));
        }
    }

    /// <summary>Verifies command-level mapping is cancelled by the original default deadline.</summary>
    /// <param name="command">The lifecycle command.</param>
    /// <param name="kind">The manifest generation.</param>
    /// <returns>The bounded mapping assertions.</returns>
    [Theory]
    [InlineData("run", "v1")]
    [InlineData("debug", "v1")]
    [InlineData("test", "v1")]
    [InlineData("run", "v2")]
    [InlineData("debug", "v2")]
    public async Task MappingConsumesOriginalDefaultDeadlineAsync(string command, string kind)
    {
        SkipWindows();
        using PlatformManifestTestWorkspace workspace = new();
        string manifest = kind == "v2" ? workspace.Save() : CompositionTestFiles.CopyExecutableManifest(ExecutableManifest(), workspace.Root);
        bool mappingCancelled = false;
        CompositionEngineOptions options = Options(workspace.Root, "unused.dll") with
        {
            ReadinessTimeout = TimeSpan.FromSeconds(8),
            RootManifestCheckOverride = (_, _) => Task.FromResult(true),
            MappingResolverOverride = async (_, _, token) =>
            {
                try
                {
                    await Task.Delay(TimeSpan.FromSeconds(30), token).ConfigureAwait(false);
                    return CompositionTestFiles.CreatePlatformMapping(workspace.Root);
                }
                catch (OperationCanceledException)
                {
                    mappingCancelled = true;
                    throw;
                }
            },
        };
        StringWriter output = new();
        await using (output.ConfigureAwait(true))
        {
            Stopwatch elapsed = Stopwatch.StartNew();
            string[] arguments = command == "test"
                ? [command, "--manifest", manifest, "--profile", "full", "--output", "json"]
                : [command, "--manifest", manifest, "--output", "json"];
            int exit = await ModuleCommandApplication.InvokeAsync(arguments, output, TextWriter.Null, TestContext.Current.CancellationToken, typeof(ModuleCommandApplication).Assembly.Location, options).ConfigureAwait(true);
            exit.ShouldBe((int)ToolExitCode.TopologyOrLifecycle, output.ToString());
            elapsed.Elapsed.ShouldBeLessThan(TimeSpan.FromSeconds(16));
            mappingCancelled.ShouldBeTrue();
            output.ToString().ShouldContain("HXR021");
            using JsonDocument formatted = JsonDocument.Parse(output.ToString());
            formatted.RootElement.GetProperty("diagnostics").EnumerateArray().ShouldContain(diagnostic => diagnostic.GetProperty("message").GetString()!.Contains("diagnostics='", StringComparison.Ordinal));
            string summary = Directory.GetFiles(Path.Combine(options.StateDirectory, "diagnostics"), "summary.json", SearchOption.AllDirectories).Single();
            using JsonDocument retained = JsonDocument.Parse(await File.ReadAllTextAsync(summary, TestContext.Current.CancellationToken).ConfigureAwait(true));
            retained.RootElement.GetProperty("durationSeconds").GetDouble().ShouldBeGreaterThanOrEqualTo(1.8);
        }
    }

    /// <summary>Verifies a dependency-only override applies to mapping and its elapsed time reaches run state.</summary>
    /// <param name="command">The lifecycle command.</param>
    /// <returns>The override and duration assertions.</returns>
    [Theory]
    [InlineData("run")]
    [InlineData("debug")]
    public async Task DependencyOverrideIncludesMappingDurationAsync(string command)
    {
        SkipWindows();
        using PlatformManifestTestWorkspace workspace = new();
        workspace.Change("modules.0.lifecycle.tasks", "[]");
        workspace.Change("modules.0.identity.moduleId", "\"mcpcli\"");
        workspace.Change("modules.0.identity.dependencies", "[\"memories\"]");
        SourceMapping mapping = CompositionTestFiles.CreatePlatformMapping(workspace.Root);
        SetDependencyStartup(mapping, 15, null);
        string appHost = await CompositionTestFiles.BuildFakeAppHostAsync(workspace.Root, "ready", TestContext.Current.CancellationToken).ConfigureAwait(true);
        CompositionEngineOptions options = Options(workspace.Root, appHost) with
        {
            SourceMapping = mapping,
            ReadinessTimeout = TimeSpan.FromSeconds(3),
            RootManifestCheckOverride = (_, _) => Task.FromResult(true),
            MappingResolverOverride = async (_, _, token) =>
            {
                await Task.Delay(TimeSpan.FromSeconds(3.5), token).ConfigureAwait(false);
                return mapping;
            },
            PlatformModelBuildOverride = (_, _, _) => Task.FromResult(appHost),
            McpCliBuildOverride = (_, run, _) => Task.FromResult(PlatformManifestCommand.McpCliToolPath(run)),
        };
        StringWriter output = new();
        await using (output.ConfigureAwait(true))
        {
            int exit = await ModuleCommandApplication.InvokeAsync([command, "--manifest", workspace.Save(), "--output", "json"], output, TextWriter.Null, TestContext.Current.CancellationToken, typeof(ModuleCommandApplication).Assembly.Location, options).ConfigureAwait(true);
            exit.ShouldBe((int)ToolExitCode.Success, output.ToString());
            using JsonDocument result = JsonDocument.Parse(output.ToString());
            string runId = result.RootElement.GetProperty("runId").GetString()!;
            CompositionEngine engine = new(options);
            try
            {
                CompositionRunState state = (await engine.StateStore.TryReadAsync(runId, TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldNotBeNull();
                state.StartupDurationSeconds.ShouldNotBeNull().ShouldBeGreaterThanOrEqualTo(3.5);
                state.EffectiveDeadlineSeconds.ShouldBe(15);
                state.EffectiveDeadlineModuleId.ShouldBe("memories");
            }
            finally
            {
                _ = await engine.DownAsync(runId, TestContext.Current.CancellationToken).ConfigureAwait(true);
            }
        }
    }

    /// <summary>Verifies a dependency task runs once in its owner's repository and its descendant belongs to down.</summary>
    /// <returns>The owner-path and process-scoping assertions.</returns>
    [Fact]
    public async Task DependencyTaskDescendantIsOwnedAndForeignProcessesSurviveAsync()
    {
        SkipWindows();
        using PlatformManifestTestWorkspace workspace = new();
        workspace.Change("modules.0.lifecycle.tasks", "[]");
        workspace.Change("modules.0.identity.moduleId", "\"mcpcli\"");
        workspace.Change("modules.0.identity.dependencies", "[\"memories\"]");
        SourceMapping mapping = CompositionTestFiles.CreatePlatformMapping(workspace.Root);
        string owner = mapping.Entries.Single(entry => entry.Identity == "Hexalith.Memories").Path!;
        CompositionTestFiles.WriteScript(Path.Combine(owner, "tools", "verify.sh"), "pwd > task-directory\nprintf x >> task-count\nsleep 120 >/dev/null 2>&1 &\necho $! > descendant\n");
        SetDependencyStartup(mapping, 30, "tools/verify.sh");
        string appHost = await CompositionTestFiles.BuildFakeAppHostAsync(workspace.Root, "ready", TestContext.Current.CancellationToken).ConfigureAwait(true);
        CompositionEngine engine = new(Options(workspace.Root, appHost) with
        {
            SourceMapping = mapping,
            PlatformModelBuildOverride = (_, _, _) => Task.FromResult(appHost),
            McpCliBuildOverride = (_, run, _) => Task.FromResult(PlatformManifestCommand.McpCliToolPath(run)),
        });
        using Process foreign = Process.Start(new ProcessStartInfo("sleep", "120") { UseShellExecute = false })!;
        CompositionStartResult result = await engine.StartAsync(workspace.Save(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        Process? descendant = null;
        bool stopped = false;
        try
        {
            result.IsReady.ShouldBeTrue(string.Join(';', result.Result.Diagnostics.Select(diagnostic => diagnostic.Message)));
            (await File.ReadAllTextAsync(Path.Combine(owner, "task-directory"), TestContext.Current.CancellationToken).ConfigureAwait(true)).Trim().ShouldBe(owner);
            (await File.ReadAllTextAsync(Path.Combine(owner, "task-count"), TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldBe("x");
            descendant = Process.GetProcessById(int.Parse((await File.ReadAllTextAsync(Path.Combine(owner, "descendant"), TestContext.Current.CancellationToken).ConfigureAwait(true)).Trim(), System.Globalization.CultureInfo.InvariantCulture));
            (await engine.Scanner.FindAsync(result.RunId!, TestContext.Current.CancellationToken).ConfigureAwait(true)).ProcessIds.ShouldContain(descendant.Id);
            _ = await engine.DownAsync(result.Session!, TestContext.Current.CancellationToken).ConfigureAwait(true);
            stopped = true;
            descendant.HasExited.ShouldBeTrue();
            foreign.HasExited.ShouldBeFalse();
        }
        finally
        {
            if (result.Session is not null && !stopped)
            {
                _ = await engine.DownAsync(result.Session, CancellationToken.None).ConfigureAwait(true);
            }

            Kill(descendant);
            descendant?.Dispose();
            Kill(foreign);
        }
    }

    /// <summary>Verifies task side effects happen once and stale health cannot finish startup.</summary>
    /// <param name="regress">Whether health degrades during the successful task.</param>
    /// <returns>The freshness assertions.</returns>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task SuccessfulTaskRequiresFreshHealthAndRunsOnceAsync(bool regress)
    {
        SkipWindows();
        using PlatformManifestTestWorkspace workspace = new();
        string appHost = await CompositionTestFiles.BuildFakeAppHostAsync(workspace.Root, regress ? "post-task-regression" : "ready", TestContext.Current.CancellationToken).ConfigureAwait(true);
        string marker = Path.Combine(Path.GetDirectoryName(appHost)!, "regressed");
        CompositionTestFiles.WriteScript(Path.Combine(workspace.Root, "verify.sh"), "printf x >> task-count\ntouch '" + marker + "'\n");
        workspace.Change("modules.0.lifecycle.tasks.0.executable", "\"verify.sh\"");
        CompositionEngine engine = new(Options(workspace.Root, appHost) with
        {
            ReadinessTimeout = TimeSpan.FromSeconds(5),
            SourceMapping = CompositionTestFiles.CreatePlatformMapping(workspace.Root),
            PlatformModelBuildOverride = (_, _, _) => Task.FromResult(appHost),
        });
        CompositionStartResult result = await engine.StartAsync(workspace.Save(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        try
        {
            (await File.ReadAllTextAsync(Path.Combine(workspace.Root, "task-count"), TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldBe("x");
            result.IsReady.ShouldBe(!regress, string.Join(';', result.Result.Diagnostics.Select(diagnostic => diagnostic.Message)));
            if (regress)
            {
                result.Result.Outcome.RuleId.ShouldBe("HXR021");
                result.Result.Diagnostics.ShouldContain(diagnostic => diagnostic.Message.Contains("module-health-unhealthy", StringComparison.Ordinal));
                CompositionRunState state = (await engine.StateStore.TryReadAsync(result.RunId!, TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldNotBeNull();
                state.ReadinessResults.ShouldContain(resource => resource.Name == "eventstore" && resource.State == "Unhealthy");
            }
            else
            {
                _ = result.Session!.Readiness.RefreshId.ShouldNotBeNull();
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

    /// <summary>Verifies the deadline is checked again after the final readiness read.</summary>
    /// <returns>The ready-transition assertions.</returns>
    [Fact]
    public async Task DeadlineAtFinalReadyCommitRefusesSuccessAsync()
    {
        SkipWindows();
        using PlatformManifestTestWorkspace workspace = new();
        string appHost = await CompositionTestFiles.BuildFakeAppHostAsync(workspace.Root, "ready", TestContext.Current.CancellationToken).ConfigureAwait(true);
        bool reachedCommit = false;
        CompositionEngine engine = new(Options(workspace.Root, appHost) with
        {
            ReadinessTimeout = TimeSpan.FromSeconds(8),
            BeforeReadyCommitOverride = async token =>
            {
                reachedCommit = true;
                await Task.Delay(TimeSpan.FromSeconds(8), token).ConfigureAwait(false);
            },
        });
        CompositionStartResult result = await engine.StartAsync(ExecutableManifest(), TestContext.Current.CancellationToken).ConfigureAwait(true);
        reachedCommit.ShouldBeTrue();
        result.IsReady.ShouldBeFalse();
        result.Result.Outcome.RuleId.ShouldBe("HXR021");
        CompositionRunState state = (await engine.StateStore.TryReadAsync(result.RunId!, TestContext.Current.CancellationToken).ConfigureAwait(true)).ShouldNotBeNull();
        state.Status.ShouldBe(CompositionRunStatus.Failed);
    }

    private static void SetDependencyStartup(SourceMapping mapping, int seconds, string? executable)
    {
        string path = Path.Combine(mapping.Entries.Single(entry => entry.Identity == "Hexalith.Memories").Path!, "module", "hexalith.module-manifest.v2.json");
        JsonNode document = JsonNode.Parse(File.ReadAllText(path))!;
        JsonNode lifecycle = document["modules"]![0]!["lifecycle"]!;
        lifecycle["startup"] = JsonNode.Parse("{\"defaultTimeoutSeconds\":600,\"override\":{\"timeoutSeconds\":" + seconds + ",\"justification\":\"dependency verification\"}}");
        if (executable is not null)
        {
            lifecycle["tasks"] = JsonNode.Parse("[{\"name\":\"verify\",\"scope\":\"per-start-verify\",\"authorityClass\":\"application\",\"executable\":\"" + executable + "\",\"arguments\":[]}]");
        }

        File.WriteAllText(path, document.ToJsonString());
    }

    private static CompositionEngineOptions Options(string root, string appHost) => new(appHost, typeof(ModuleCommandApplication).Assembly.Location)
    {
        AspireCommand = CompositionTestFiles.CreateAspire(root),
        AspirePackagesRoot = CompositionTestFiles.CreateAspirePackages(root).Root,
        DaprHome = CompositionTestFiles.CreateDaprHome(root, CompositionToolchainPins.DaprCliVersion, CompositionToolchainPins.DaprRuntimeVersion),
        DockerCommand = CompositionTestFiles.CreateStubDocker(root),
        StateDirectory = Path.Combine(root, "state"),
        WorkspaceRoot = Path.Combine(root, "workspaces"),
        ReadinessTimeout = TimeSpan.FromSeconds(30),
        StopTimeout = TimeSpan.FromSeconds(5),
    };

    private static string ExecutableManifest() => Path.Combine(CompositionTestFiles.RepositoryRoot(), "test", "fixtures", "module", "executable", "hexalith.module-manifest.v1.json");

    private static void SkipWindows()
    {
        if (OperatingSystem.IsWindows())
        {
            Assert.Skip("The fake toolchain uses POSIX scripts and process environment tags.");
        }
    }

    private static void Kill(Process? process)
    {
        if (process?.HasExited == false)
        {
            process.Kill(entireProcessTree: true);
        }
    }
}
