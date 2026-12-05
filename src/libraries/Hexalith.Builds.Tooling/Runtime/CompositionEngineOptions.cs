// <copyright file="CompositionEngineOptions.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.Runtime;

using Hexalith.Builds.Tooling.Manifest;
using Hexalith.Builds.Tooling.Workspace;

/// <summary>
/// Options for the runner composition engine.
/// </summary>
/// <param name="AppHostAssemblyPath">The absolute path of the built Builds-owned AppHost assembly.</param>
/// <param name="DescriptorChildEntryAssemblyPath">The absolute path of the runner assembly hosting the descriptor child command.</param>
public sealed record CompositionEngineOptions(string AppHostAssemblyPath, string DescriptorChildEntryAssemblyPath)
{
    /// <summary>Gets the external durable receipt used by the same CI job to recover exact ownership before allocation.</summary>
    public string? CiOwnerReceiptPath { get; init; }

    /// <summary>Gets a value indicating whether the independent CI finalizer observed actual job cancellation.</summary>
    public bool CiJobCancelled { get; init; }

    /// <summary>Gets an optional explicit EventStore HTTP endpoint port; other endpoints remain independently allocated.</summary>
    public int? EventStorePort { get; init; }

    /// <summary>Gets the immutable authenticated candidate decision and producing attempt.</summary>
    public CandidatePolicy.CandidatePolicyBinding? CandidatePolicy { get; init; }

    /// <summary>Gets the original command request time, including source mapping and other setup.</summary>
    public DateTimeOffset? StartupRequestedAtUtc { get; init; }

    /// <summary>Gets the caller's explicit original Release producer identity.</summary>
    public NativeBuildHandoff? NativeBuildHandoff { get; init; }

    /// <summary>Gets the already-resolved workspace source mapping.</summary>
    public SourceMapping? SourceMapping { get; init; }

    /// <summary>
    /// Gets the verified Dapr home, or null to read <c>HEXALITH_DAPR_HOME</c>.
    /// </summary>
    public string? DaprHome { get; init; }

    /// <summary>
    /// Gets the NuGet global packages folder holding the catalog Aspire DCP and dashboard packages, or null for
    /// <c>NUGET_PACKAGES</c> or the user default.
    /// </summary>
    public string? AspirePackagesRoot { get; init; }

    /// <summary>Gets the Aspire CLI executable used for the startup version probe.</summary>
    public string AspireCommand { get; init; } = "aspire";

    /// <summary>Gets the finite bound on the Aspire version probe.</summary>
    public TimeSpan AspireProbeTimeout { get; init; } = TimeSpan.FromSeconds(20);

    /// <summary>
    /// Gets the Docker CLI command.
    /// </summary>
    public string DockerCommand { get; init; } = "docker";

    /// <summary>
    /// Gets the per-user run-state directory.
    /// </summary>
    public string StateDirectory { get; init; } = CompositionRunStateStore.DefaultDirectory();

    /// <summary>
    /// Gets the per-user root of run workspaces.
    /// </summary>
    public string WorkspaceRoot { get; init; } = CompositionWorkspace.DefaultRoot();

    /// <summary>
    /// Gets the startup deadline used when no module declares a finite override. The clock starts at the start request.
    /// </summary>
    public TimeSpan ReadinessTimeout { get; init; } = TimeSpan.FromSeconds(SupportedPlatformManifestSchemas.DefaultStartupTimeoutSeconds);

    /// <summary>
    /// Gets a value indicating whether this start is <c>debug</c>: source projects build in Debug and process ids are reported.
    /// </summary>
    public bool DebugAttach { get; init; }

    /// <summary>
    /// Gets the bound on a graceful AppHost stop before the process tree is killed.
    /// </summary>
    public TimeSpan StopTimeout { get; init; } = TimeSpan.FromSeconds(90);

    /// <summary>
    /// Gets an optional absolute file that mirrors AppHost and resource console output for local diagnosis. Null discards it.
    /// </summary>
    public string? AppHostLogPath { get; init; }

    /// <summary>
    /// Gets a value indicating whether the AppHost stays up after the public run command exits.
    /// </summary>
    public bool PersistAfterParentExit { get; init; }

    /// <summary>
    /// Gets a value indicating whether the full persisted profile starts a second EventStore instance.
    /// </summary>
    public bool EnableSecondEventStoreInstance { get; init; }

    /// <summary>Gets the explicit additive reference owners requested for a fresh qualification run.</summary>
    public IReadOnlyList<string> QualificationOwners { get; init; } = [];

    /// <summary>Gets the ordered planned attached suites requested to run against a fresh live owner before teardown.</summary>
    public IReadOnlyList<string> AttachedProfiles { get; init; } = [];

    /// <summary>Gets the immutable selected module-owned test binding, when present.</summary>
    public ModuleTestSelection? SelectedTest { get; init; }

    /// <summary>Gets compatible batch entries selected before startup.</summary>
    public IReadOnlyList<ModuleTestSelection> SelectedTests { get; init; } = [];

    /// <summary>Gets a value indicating whether local selected-test failures retain surviving resources until explicit down.</summary>
    public bool RetainOnFailure { get; init; }

    /// <summary>Gets the effective deadline already discovered from the authoritative closure before mapping.</summary>
    internal CompositionEffectiveDeadline? StartupDiscoveryDeadline { get; init; }

    /// <summary>Gets the verified producer inventory retained for this owner.</summary>
    internal PreparedNativeBuild? PreparedNativeBuild { get; init; }

    /// <summary>Gets the executor captured before setup and retained through issuance.</summary>
    internal TestEnvironment.ExecutingToolIdentity? ExecutingTool { get; init; }

    /// <summary>Gets a test-only replacement for hashing the executing binaries.</summary>
    internal Func<TestEnvironment.ExecutingToolIdentity>? ExecutingToolCaptureOverride { get; init; }

    /// <summary>Gets the owner's cancellation separately from the finite selected execution clock.</summary>
    internal CancellationToken? SelectedExecutionOwnerToken { get; init; }

    /// <summary>Gets a local-fixture replacement for the authenticated HTTP transport.</summary>
    internal CandidatePolicy.CandidateGateClient? CandidateGateClientOverride { get; init; }

    /// <summary>Gets a test-only profile execution replacement for process-boundary verification.</summary>
    internal Func<CompositionRunSession, PersistedProfileDefinition, CancellationToken, Task<Diagnostics.ToolCommandResult>>? ProfileExecutorOverride { get; init; }

    /// <summary>Gets a test-only native dotnet command replacement.</summary>
    internal string? NativeDotnetCommand { get; init; }

    /// <summary>Gets an offline replacement for the existing root-owned manifest check.</summary>
    internal Func<string, CancellationToken, Task<bool>>? RootManifestCheckOverride { get; init; }

    /// <summary>Gets an offline replacement for the existing source-mapping resolver.</summary>
    internal Func<string, WorkspaceMode, CancellationToken, Task<SourceMapping>>? MappingResolverOverride { get; init; }

    /// <summary>Gets explicit offline release-declaration authorities for fixture verification.</summary>
    internal Func<CompositionDeclarationOptions, CompositionDeclarationOptions>? DeclarationOptionsOverride { get; init; }

    /// <summary>Gets a test-only replacement for the selected v2 session start boundary.</summary>
    internal Func<string, ModuleTestSelection, CancellationToken, Task<CompositionStartResult>>? SelectedPlatformStartOverride { get; init; }

    /// <summary>Gets the longest pause between reads while an owner's success cleanup waits for live attachment holds.</summary>
    internal TimeSpan HoldPollInterval { get; init; } = TimeSpan.FromSeconds(1);

    /// <summary>Gets how long an attached suite request waits for the live owner to pick it up before it is recorded as failed.</summary>
    internal TimeSpan AttachedPickupTimeout { get; init; } = TimeSpan.FromSeconds(30);

    /// <summary>Gets a test-only replacement for the run-tag process discovery of attached runs only.</summary>
    internal Func<string, CancellationToken, (IReadOnlyList<int> ProcessIds, bool Verified)>? AttachedProcessDiscoveryOverride { get; init; }

    /// <summary>Gets a test-only CI policy override.</summary>
    internal bool? ContinuousIntegrationOverride { get; init; }

    /// <summary>Gets a test-only boundary before cleanup request bookkeeping is durably published.</summary>
    internal Func<CancellationToken, Task>? BeforeCleanupRequestWriteOverride { get; init; }

    /// <summary>Gets a test-only boundary immediately before the final ready deadline check.</summary>
    internal Func<CancellationToken, Task>? BeforeReadyCommitOverride { get; init; }

    /// <summary>Gets a test-only replacement for the v2 session start boundary.</summary>
    internal Func<string, CancellationToken, Task<CompositionStartResult>>? PlatformStartOverride { get; init; }

    /// <summary>Gets a test-only replacement for compiling the Platform model.</summary>
    internal Func<SourceMapping, string, CancellationToken, Task<string>>? PlatformModelBuildOverride { get; init; }

    /// <summary>Gets a test-only replacement for building the run-scoped McpCli tool.</summary>
    internal Func<SourceMapping, string, CancellationToken, Task<string>>? McpCliBuildOverride { get; init; }

    /// <summary>Gets a test-only replacement for bounded v2 session cleanup.</summary>
    internal Func<CompositionRunSession, CancellationToken, Task<CompositionDownResult>>? PlatformDownOverride { get; init; }
}
