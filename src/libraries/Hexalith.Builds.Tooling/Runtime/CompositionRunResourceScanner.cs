// <copyright file="CompositionRunResourceScanner.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.Runtime;

using System.Diagnostics;
using System.Globalization;
using System.Text;

/// <summary>
/// Finds and removes resources tagged with one run identity: containers by label and processes by environment tag.
/// </summary>
/// <param name="dockerCommand">The Docker CLI command.</param>
public sealed class CompositionRunResourceScanner(string dockerCommand)
{
    private static readonly TimeSpan _dockerTimeout = TimeSpan.FromSeconds(60);

    /// <summary>Gets the exact environment entry that distinguishes the processes being observed.</summary>
    internal string ProcessEnvironmentVariable { get; init; } = CompositionEnvironment.RunId;

    /// <summary>Gets an internal exact-process discovery seam for supported-host verification.</summary>
    internal Func<string, CancellationToken, (IReadOnlyList<int> ProcessIds, bool Verified)>? ProcessDiscoveryOverride { get; init; }

    /// <summary>Gets a test-only observation after an owned process identity has been discovered.</summary>
    internal Action<int>? ProcessMatchedOverride { get; init; }

    /// <summary>Gets the Linux procfs root directory used for process discovery.</summary>
    internal string LinuxProcRoot { get; init; } = "/proc";

    /// <summary>Gets an optional reader for Linux process environment files used in deterministic discovery tests.</summary>
    internal Func<string, byte[]>? LinuxEnvironmentReaderOverride { get; init; }

    private Dictionary<int, long> PreexistingProcessStarts { get; init; } = [];

    /// <summary>
    /// Lists every resource still tagged with the run identity.
    /// </summary>
    /// <param name="runId">The run identity.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>The tagged resources.</returns>
    /// <exception cref="ArgumentException">The run identity is malformed.</exception>
    public async Task<CompositionRunResources> FindAsync(string runId, CancellationToken cancellationToken)
    {
        if (!CompositionRunPlanFactory.IsRunId(runId))
        {
            throw new ArgumentException("The run identity must be 32 lowercase hexadecimal characters.", nameof(runId));
        }

        IReadOnlyList<string>? containers = await FindContainersAsync(runId, cancellationToken).ConfigureAwait(false);
        (IReadOnlyList<int> processes, bool verified) = ProcessDiscoveryOverride?.Invoke(runId, cancellationToken)
            ?? FindTaggedProcesses(runId, cancellationToken);
        return new CompositionRunResources(containers ?? [], processes, Unverified: containers is null || !verified)
        {
            DiscoveryFailures = [.. containers is null ? new string[] { "containers" } : [], .. !verified ? new string[] { "processes" } : []],
        };
    }

    /// <summary>
    /// Removes every resource tagged with the run identity, with bounded retries.
    /// </summary>
    /// <param name="runId">The run identity.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>The resources still present after the bound.</returns>
    public async Task<CompositionRunResources> RemoveAsync(string runId, CancellationToken cancellationToken)
    {
        CompositionRunResources remaining = new([], [], true);
        try
        {
            remaining = await FindAsync(runId, cancellationToken).ConfigureAwait(false);
            for (int attempt = 0; attempt < 5 && !remaining.IsEmpty; attempt++)
            {
                foreach (int processId in remaining.ProcessIds)
                {
                    TryKill(processId);
                }

                if (remaining.ContainerIds.Count > 0)
                {
                    _ = await CompositionProcess.RunAsync(
                        CompositionProcess.CreateStartInfo(dockerCommand, ["rm", "--force", "--volumes", .. remaining.ContainerIds], null, null),
                        _dockerTimeout,
                        cancellationToken).ConfigureAwait(false);
                }

                await Task.Delay(TimeSpan.FromSeconds(1), cancellationToken).ConfigureAwait(false);
                CompositionRunResources observed = await FindAsync(runId, cancellationToken).ConfigureAwait(false);
                remaining = observed with
                {
                    ContainerIds = observed.DiscoveryFailures.Contains("containers", StringComparer.Ordinal) ? [.. observed.ContainerIds.Concat(remaining.ContainerIds).Distinct(StringComparer.Ordinal)] : observed.ContainerIds,
                    ProcessIds = observed.DiscoveryFailures.Contains("processes", StringComparer.Ordinal) ? [.. observed.ProcessIds.Concat(remaining.ProcessIds).Distinct()] : observed.ProcessIds,
                };
            }

            return remaining;
        }
        catch (Exception exception) when (exception is OperationCanceledException or IOException or UnauthorizedAccessException)
        {
            return remaining with { Unverified = true, DiscoveryFailures = [.. remaining.DiscoveryFailures, "cleanup-verification"] };
        }
    }

    /// <summary>Captures pre-existing process identities before a fresh private native tag can be issued.</summary>
    /// <returns>A scanner that distinguishes new unreadable native work from unrelated pre-existing processes.</returns>
    internal static CompositionRunResourceScanner CreateNativeScanner()
    {
        Dictionary<int, long> existing = [];
        Process[] processes = Process.GetProcesses();
        try
        {
            foreach (int processId in processes.Select(process => process.Id))
            {
                if (ProcessStartTicks(processId) is { } started)
                {
                    existing.Add(processId, started);
                }
            }
        }
        finally
        {
            foreach (Process process in processes)
            {
                process.Dispose();
            }
        }

        return new CompositionRunResourceScanner(string.Empty)
        {
            ProcessEnvironmentVariable = NativeTestHandoff._nativeExecutionId,
            PreexistingProcessStarts = existing,
        };
    }

    /// <summary>Checks both PID and start identity before excluding a process that predates a native execution.</summary>
    /// <param name="processId">The current process identity.</param>
    /// <param name="baseline">The original pre-launch process observations.</param>
    /// <returns>Whether the same process was already running before launch.</returns>
    internal static bool WasRunningBefore(int processId, Dictionary<int, long> baseline) =>
        baseline.TryGetValue(processId, out long started) && ProcessStartTicks(processId) == started;

    /// <summary>Parses the four Linux procfs status UID fields (Real, Effective, Saved, and FS).</summary>
    /// <param name="statusLines">The lines read from a Linux <c>/proc/&lt;pid&gt;/status</c> or <c>/proc/self/status</c> file.</param>
    /// <returns>The four parsed UID values when exactly one well-formed <c>Uid:</c> line is present; otherwise <see langword="null"/>.</returns>
    internal static IReadOnlyList<uint>? TryParseStatusUids(IEnumerable<string> statusLines)
    {
        uint[]? parsed = null;
        foreach (string line in statusLines)
        {
            if (!line.StartsWith("Uid:", StringComparison.Ordinal))
            {
                continue;
            }

            if (parsed is not null || line.Length <= 4 || (line[4] != '\t' && line[4] != ' '))
            {
                return null;
            }

            string[] fields = line[4..].Split(['\t', ' '], StringSplitOptions.RemoveEmptyEntries);
            if (fields.Length != 4)
            {
                return null;
            }

            uint[] values = new uint[4];
            for (int index = 0; index < 4; index++)
            {
                if (!uint.TryParse(fields[index], NumberStyles.None, CultureInfo.InvariantCulture, out values[index]))
                {
                    return null;
                }
            }

            parsed = values;
        }

        return parsed;
    }

    /// <summary>Checks whether two four-field Linux UID sets are completely disjoint.</summary>
    /// <param name="currentUids">The current process's Real, Effective, Saved, and FS UIDs.</param>
    /// <param name="targetUids">The target process's Real, Effective, Saved, and FS UIDs.</param>
    /// <returns><see langword="true"/> only when both sets have four entries and share no UID.</returns>
    internal static bool HasNoMatchingUid(IReadOnlyList<uint> currentUids, IReadOnlyList<uint> targetUids)
    {
        if (currentUids.Count != 4 || targetUids.Count != 4)
        {
            return false;
        }

        for (int targetIndex = 0; targetIndex < 4; targetIndex++)
        {
            uint targetUid = targetUids[targetIndex];
            for (int currentIndex = 0; currentIndex < 4; currentIndex++)
            {
                if (currentUids[currentIndex] == targetUid)
                {
                    return false;
                }
            }
        }

        return true;
    }

    /// <summary>Lists only processes tagged with a run identity, such as an attached run's children.</summary>
    /// <param name="runId">The run identity carried by the process environment tag.</param>
    /// <param name="cancellationToken">The scan allowance.</param>
    /// <returns>The tagged processes and whether absence is verified.</returns>
    /// <exception cref="ArgumentException">The run identity is malformed.</exception>
    internal (IReadOnlyList<int> ProcessIds, bool Verified) FindTaggedProcesses(string runId, CancellationToken cancellationToken)
    {
        ArgumentException.ThrowIfNullOrWhiteSpace(runId);
        _ = CompositionRunPlanFactory.IsRunId(runId) ? runId : throw new ArgumentException("The run identity must be 32 lowercase hexadecimal characters.", nameof(runId));
        return ProcessDiscoveryOverride?.Invoke(runId, cancellationToken)
            ?? (OperatingSystem.IsLinux() ? FindLinuxProcesses(runId, cancellationToken) : CompositionProcessEnvironmentReader.Find(runId, cancellationToken, ProcessEnvironmentVariable, PreexistingProcessStarts));
    }

    /// <summary>Scans a Linux procfs directory tree for processes tagged with a run identity.</summary>
    /// <param name="runId">The run identity carried by the process environment tag.</param>
    /// <param name="cancellationToken">The scan allowance.</param>
    /// <returns>The tagged processes and whether absence is verified.</returns>
    internal (IReadOnlyList<int> ProcessIds, bool Verified) FindLinuxProcesses(string runId, CancellationToken cancellationToken)
    {
        if (!Directory.Exists(LinuxProcRoot))
        {
            return ([], false);
        }

        Func<string, byte[]> readEnvironment = LinuxEnvironmentReaderOverride ?? File.ReadAllBytes;
        byte[] tag = Encoding.ASCII.GetBytes(ProcessEnvironmentVariable + "=" + runId);
        int self = Environment.ProcessId;
        List<int> matches = [];
        bool verified = true;
        IReadOnlyList<uint>? currentUids = null;
        bool currentUidsLoaded = false;
        foreach (string directory in Directory.EnumerateDirectories(LinuxProcRoot))
        {
            if (cancellationToken.IsCancellationRequested)
            {
                return ([.. matches.Order()], false);
            }

            if (!int.TryParse(Path.GetFileName(directory), NumberStyles.None, CultureInfo.InvariantCulture, out int processId) || processId == self)
            {
                continue;
            }

            try
            {
                byte[] environment = readEnvironment(Path.Combine(directory, "environ"));
                if (ContainsEntry(environment, tag))
                {
                    matches.Add(processId);
                    ProcessMatchedOverride?.Invoke(processId);
                }
            }
            catch (Exception exception) when (exception is IOException or UnauthorizedAccessException)
            {
                if (ProcessEnvironmentVariable == CompositionEnvironment.RunId)
                {
                    // Preserve the established owner scanner behavior for inaccessible foreign processes.
                    continue;
                }

                if (WasRunningBefore(processId, PreexistingProcessStarts))
                {
                    // A process that predates the private tag cannot have inherited this native execution's identity.
                    continue;
                }

                if (exception is UnauthorizedAccessException)
                {
                    if (!IsUnrelatedOrZombieLinuxProcess(directory, LinuxProcRoot, ref currentUids, ref currentUidsLoaded))
                    {
                        verified = false;
                    }

                    continue;
                }

                if (!IsExitedOrZombieLinuxProcess(directory))
                {
                    verified = false;
                }
            }
        }

        return ([.. matches.Order()], verified && !cancellationToken.IsCancellationRequested);
    }

    /// <summary>Kills processes tagged with a run identity with bounded retries, never touching other runs.</summary>
    /// <param name="runId">The run identity carried by the process environment tag.</param>
    /// <param name="cancellationToken">The stop allowance.</param>
    /// <returns>The processes still tagged after the bound and whether absence is verified.</returns>
    internal async Task<(IReadOnlyList<int> ProcessIds, bool Verified)> RemoveTaggedProcessesAsync(string runId, CancellationToken cancellationToken)
    {
        IReadOnlyList<int> remaining = [];
        bool verified;
        try
        {
            cancellationToken.ThrowIfCancellationRequested();
            (remaining, verified) = FindTaggedProcesses(runId, cancellationToken);

            // An unreadable process may be transient; absence is not verified until a later complete scan.
            for (int attempt = 0; attempt < 5 && (remaining.Count > 0 || !verified); attempt++)
            {
                foreach (int processId in remaining)
                {
                    cancellationToken.ThrowIfCancellationRequested();
                    TryKill(processId);
                }

                await Task.Delay(TimeSpan.FromMilliseconds(100 * (attempt + 1)), cancellationToken).ConfigureAwait(false);
                (remaining, verified) = FindTaggedProcesses(runId, cancellationToken);
            }
        }
        catch (OperationCanceledException)
        {
            // The allowance ended: report what is still known rather than claiming a stop.
            return (remaining, false);
        }

        return (remaining, verified);
    }

    private static bool IsUnrelatedOrZombieLinuxProcess(string processDirectory, string procRoot, ref IReadOnlyList<uint>? currentUids, ref bool currentUidsLoaded)
    {
        string[] status;
        try
        {
            status = File.ReadAllLines(Path.Combine(processDirectory, "status"));
        }
        catch (Exception readFailure) when (readFailure is IOException or UnauthorizedAccessException)
        {
            return false;
        }

        if (IsZombieStatus(status))
        {
            return true;
        }

        if (!currentUidsLoaded)
        {
            currentUidsLoaded = true;
            currentUids = TryReadStatusUids(Path.Combine(procRoot, "self", "status"));
        }

        return currentUids is not null
            && TryParseStatusUids(status) is { } targetUids
            && HasNoMatchingUid(currentUids, targetUids);
    }

    private static bool IsExitedOrZombieLinuxProcess(string processDirectory)
    {
        try
        {
            string[] status = File.ReadAllLines(Path.Combine(processDirectory, "status"));
            return IsZombieStatus(status);
        }
        catch (Exception readFailure) when (readFailure is IOException or UnauthorizedAccessException)
        {
            return !Directory.Exists(processDirectory);
        }
    }

    private static bool IsZombieStatus(string[] status) =>
        status.Any(line => line.StartsWith("State:", StringComparison.Ordinal) && line.Contains("Z (zombie)", StringComparison.Ordinal));

    private static IReadOnlyList<uint>? TryReadStatusUids(string statusPath)
    {
        try
        {
            return TryParseStatusUids(File.ReadAllLines(statusPath));
        }
        catch (Exception readFailure) when (readFailure is IOException or UnauthorizedAccessException)
        {
            return null;
        }
    }

    private static long? ProcessStartTicks(int processId)
    {
        try
        {
            using Process process = Process.GetProcessById(processId);
            return process.StartTime.ToUniversalTime().Ticks;
        }
        catch (Exception exception) when (exception is ArgumentException or InvalidOperationException or System.ComponentModel.Win32Exception or NotSupportedException)
        {
            return null;
        }
    }

    private static bool ContainsEntry(byte[] environment, byte[] entry)
    {
        int start = 0;
        while (start < environment.Length)
        {
            int end = Array.IndexOf(environment, (byte)0, start);
            if (end < 0)
            {
                end = environment.Length;
            }

            if (environment.AsSpan(start, end - start).SequenceEqual(entry))
            {
                return true;
            }

            start = end + 1;
        }

        return false;
    }

    private static void TryKill(int processId)
    {
        try
        {
            using Process process = Process.GetProcessById(processId);
            process.Kill(entireProcessTree: true);
        }
        catch (Exception exception) when (exception is ArgumentException or InvalidOperationException or System.ComponentModel.Win32Exception
            or NotSupportedException or AggregateException)
        {
            // Already exited.
        }
    }

    /// <summary>
    /// Lists the containers labelled with the run.
    /// </summary>
    /// <param name="runId">The run identity.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>The container identities, or null when the query could not be verified (never "none").</returns>
    private async Task<IReadOnlyList<string>?> FindContainersAsync(string runId, CancellationToken cancellationToken)
    {
        CompositionProcessResult result = await CompositionProcess.RunAsync(
            CompositionProcess.CreateStartInfo(
                dockerCommand,
                ["ps", "--all", "--quiet", "--no-trunc", "--filter", $"label={CompositionEnvironment.ContainerRunLabel}={runId}"],
                null,
                null),
            _dockerTimeout,
            cancellationToken).ConfigureAwait(false);
        string[] ids = result.Output.Split('\n', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);
        return result.Started && result.ExitCode == 0 && !result.TimedOut && ids.All(id => id.Length is >= 12 and <= 64 && id.All(char.IsAsciiHexDigit))
            ? [.. ids.Order(StringComparer.Ordinal)]
            : null;
    }
}
