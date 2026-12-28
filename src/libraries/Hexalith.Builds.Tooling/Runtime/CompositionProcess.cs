// <copyright file="CompositionProcess.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.Runtime;

using System.ComponentModel;
using System.Diagnostics;
using System.Runtime.CompilerServices;
using System.Text;

/// <summary>
/// Runs bounded helper processes with a scrubbed environment and captures bounded standard output and standard error.
/// </summary>
public static class CompositionProcess
{
    private const int _maximumOutputCharacters = 65_536;

    private static readonly string[] _inheritedVariables =
    [
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "LANG",
        "TMPDIR",
        "TEMP",
        "TMP",
        "SYSTEMROOT",
        "WINDIR",
        "PROGRAMDATA",
        "APPDATA",
        "LOCALAPPDATA",
        "USERPROFILE",
        "XDG_RUNTIME_DIR",
        "DOCKER_HOST",
        "DOCKER_CONFIG",
        "DOCKER_CONTEXT",
        "DOTNET_ROOT",
        "DOTNET_CLI_HOME",
        "DOTNET_NOLOGO",
        "DOTNET_CLI_TELEMETRY_OPTOUT",
        "NUGET_PACKAGES",
    ];

    /// <summary>
    /// Creates a process start description whose environment contains only an allowlist plus explicit values.
    /// </summary>
    /// <param name="fileName">The executable.</param>
    /// <param name="arguments">The arguments.</param>
    /// <param name="workingDirectory">The optional working directory.</param>
    /// <param name="environment">The explicit environment values.</param>
    /// <returns>The start description.</returns>
    public static ProcessStartInfo CreateStartInfo(
        string fileName,
        IEnumerable<string> arguments,
        string? workingDirectory,
        IReadOnlyDictionary<string, string>? environment)
    {
        ArgumentException.ThrowIfNullOrWhiteSpace(fileName);
        ArgumentNullException.ThrowIfNull(arguments);

        ProcessStartInfo start = new(fileName)
        {
            UseShellExecute = false,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            RedirectStandardInput = true,
            CreateNoWindow = true,
            WorkingDirectory = workingDirectory ?? string.Empty,
        };
        Dictionary<string, string?> inherited = [with(StringComparer.Ordinal)];
        foreach (string name in _inheritedVariables)
        {
            string? value = Environment.GetEnvironmentVariable(name);
            if (!string.IsNullOrEmpty(value))
            {
                inherited[name] = value;
            }
        }

        // SDK children retain explicit nonsecret prevention/cache controls; unrelated helpers keep the original allowlist.
        if (string.Equals(Path.GetFileNameWithoutExtension(fileName), "dotnet", StringComparison.OrdinalIgnoreCase))
        {
            foreach (string name in new[]
            {
                "DOTNET_GENERATE_ASPNET_CERTIFICATE", "DOTNET_SKIP_FIRST_TIME_EXPERIENCE", "DOTNET_ADD_GLOBAL_TOOLS_TO_PATH",
                "DOTNET_CLI_USE_MSBUILD_SERVER", "DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE", "MSBUILDDISABLENODEREUSE",
                "NUGET_HTTP_CACHE_PATH", "NUGET_PLUGINS_CACHE_PATH", "NUGET_SCRATCH",
            })
            {
                if (Environment.GetEnvironmentVariable(name) is string value)
                {
                    inherited[name] = value;
                }
            }
        }

        start.Environment.Clear();
        foreach (KeyValuePair<string, string?> pair in inherited)
        {
            start.Environment[pair.Key] = pair.Value;
        }

        if (environment is not null)
        {
            foreach (KeyValuePair<string, string> pair in environment)
            {
                start.Environment[pair.Key] = pair.Value;
            }
        }

        foreach (string argument in arguments)
        {
            start.ArgumentList.Add(argument);
        }

        return start;
    }

    /// <summary>
    /// Runs a process to completion within a bound.
    /// </summary>
    /// <param name="start">The start description.</param>
    /// <param name="timeout">The bound.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>The bounded result.</returns>
    public static Task<CompositionProcessResult> RunAsync(
        ProcessStartInfo start,
        TimeSpan timeout,
        CancellationToken cancellationToken) => RunAsync(start, timeout, _maximumOutputCharacters, cancellationToken);

    /// <summary>
    /// Starts a long-running process, returns the first standard-output line containing a marker, and stops the process.
    /// </summary>
    /// <param name="start">The start description.</param>
    /// <param name="marker">The ordinal marker text.</param>
    /// <param name="timeout">The bound.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>The first matching line, or null.</returns>
    public static async Task<string?> ReadFirstLineContainingAsync(
        ProcessStartInfo start,
        string marker,
        TimeSpan timeout,
        CancellationToken cancellationToken)
    {
        ArgumentNullException.ThrowIfNull(start);
        ArgumentException.ThrowIfNullOrWhiteSpace(marker);
        using Process process = new() { StartInfo = start };
        if (!TryStart(process, out _))
        {
            return null;
        }

        process.StandardInput.Close();
        using CancellationTokenSource bound = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        bound.CancelAfter(timeout);
        Task error = process.StandardError.BaseStream.CopyToAsync(Stream.Null, bound.Token);
        try
        {
            while (await process.StandardOutput.ReadLineAsync(bound.Token).ConfigureAwait(false) is string line)
            {
                if (line.Contains(marker, StringComparison.Ordinal))
                {
                    return line.Length > 4096 ? line[..4096] : line;
                }
            }

            return null;
        }
        catch (OperationCanceledException)
        {
            cancellationToken.ThrowIfCancellationRequested();
            return null;
        }
        finally
        {
            Kill(process);
            try
            {
                await error.ConfigureAwait(false);
            }
            catch (Exception exception) when (exception is OperationCanceledException or IOException or ObjectDisposedException)
            {
                // The helper was stopped deliberately; its diagnostic stream is not retained.
            }
        }
    }

    /// <summary>
    /// Kills a process tree best-effort.
    /// </summary>
    /// <param name="process">The process.</param>
    public static void Kill(Process process)
    {
        ArgumentNullException.ThrowIfNull(process);
        try
        {
            if (!process.HasExited)
            {
                process.Kill(entireProcessTree: true);
                _ = process.WaitForExit(10_000);
            }
        }
        catch (Exception exception) when (exception is InvalidOperationException or Win32Exception or NotSupportedException or AggregateException)
        {
            // Already exited or no longer accessible.
        }
    }

    /// <summary>Runs a process with a caller-specific bounded standard-output capture.</summary>
    /// <param name="start">The start description.</param>
    /// <param name="timeout">The bound.</param>
    /// <param name="maximumOutputCharacters">The maximum number of captured standard-output characters.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <param name="standardInput">Optional exact bytes sent to the child.</param>
    /// <returns>The bounded result.</returns>
    internal static Task<CompositionProcessResult> RunAsync(
        ProcessStartInfo start,
        TimeSpan timeout,
        int maximumOutputCharacters,
        CancellationToken cancellationToken,
        ReadOnlyMemory<byte> standardInput = default) => RunCoreAsync(start, timeout, maximumOutputCharacters, null, null, cancellationToken, standardInput: standardInput);

    /// <summary>Runs a selected native child with its own finite stop allowance and initial stop observation.</summary>
    /// <param name="start">The owned child start information.</param>
    /// <param name="timeout">The remaining execution lifetime.</param>
    /// <param name="stopTimeout">The separate total stopping allowance.</param>
    /// <param name="onStopping">Records the first deadline or owner stop signal for subsequent report and cleanup work.</param>
    /// <param name="cancellationToken">The original execution token.</param>
    /// <param name="onStopFailure">Receives surviving process identities when the tree kill cannot be confirmed within the stop allowance.</param>
    /// <param name="onStarted">Receives the started child process identity.</param>
    /// <param name="onStartedAsync">Durably records launch metadata before waiting for the child.</param>
    /// <returns>The process result, preserving owner cancellation.</returns>
    internal static Task<CompositionProcessResult> RunSelectedAsync(ProcessStartInfo start, TimeSpan timeout, TimeSpan stopTimeout, Action<long> onStopping, CancellationToken cancellationToken, Action<IReadOnlyList<int>>? onStopFailure = null, Action<int>? onStarted = null, Func<int, CancellationToken, Task>? onStartedAsync = null) =>
        RunCoreAsync(start, timeout, _maximumOutputCharacters, stopTimeout, onStopping, cancellationToken, onStopFailure, onStarted, onStartedAsync);

    private static async Task<CompositionProcessResult> RunCoreAsync(ProcessStartInfo start, TimeSpan timeout, int maximumOutputCharacters, TimeSpan? selectedStopTimeout, Action<long>? onStopping, CancellationToken cancellationToken, Action<IReadOnlyList<int>>? onStopFailure = null, Action<int>? onStarted = null, Func<int, CancellationToken, Task>? onStartedAsync = null, ReadOnlyMemory<byte> standardInput = default)
    {
        ArgumentNullException.ThrowIfNull(start);
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(maximumOutputCharacters);
        if (!standardInput.IsEmpty)
        {
            start.StandardInputEncoding = new UTF8Encoding(encoderShouldEmitUTF8Identifier: false);
        }

        using Process process = new() { StartInfo = start };
        if (!TryStart(process, out CompositionProcessStartFailure? startFailure))
        {
            return new CompositionProcessResult(false, -1, string.Empty, false) { StartFailure = startFailure };
        }

        if (standardInput.IsEmpty)
        {
            process.StandardInput.Close();
        }

        int processId = process.Id;
        using CancellationTokenSource bound = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        bound.CancelAfter(timeout);
        long stoppingAt = 0;
        CancellationTokenRegistration stopObservation = selectedStopTimeout is not null
            ? bound.Token.Register(() =>
            {
                long observed = Stopwatch.GetTimestamp();
                _ = Interlocked.CompareExchange(ref stoppingAt, observed, 0);
                onStopping?.Invoke(stoppingAt);
            })
            : default;
        await using ConfiguredAsyncDisposable stopObservationLifetime = stopObservation.ConfigureAwait(false);
        Task<(string Text, bool Truncated)> output = ReadBoundedAsync(process.StandardOutput, maximumOutputCharacters, bound.Token);
        Task<string> error = ReadTailAsync(process.StandardError, bound.Token);
        try
        {
            onStarted?.Invoke(processId);
            if (onStartedAsync is not null)
            {
                await onStartedAsync(processId, bound.Token).WaitAsync(bound.Token).ConfigureAwait(false);
            }

            if (!standardInput.IsEmpty)
            {
                await process.StandardInput.BaseStream.WriteAsync(standardInput, bound.Token).ConfigureAwait(false);
                process.StandardInput.Close();
            }

            await process.WaitForExitAsync(bound.Token).ConfigureAwait(false);
            (string text, bool truncated) = await output.ConfigureAwait(false);
            string errorText = await error.ConfigureAwait(false);
            return new CompositionProcessResult(true, process.ExitCode, text, false) { ProcessId = processId, OutputTruncated = truncated, ErrorOutput = errorText };
        }
        catch (OperationCanceledException)
        {
            if (selectedStopTimeout is { } stopTimeout)
            {
                long firstStop = Interlocked.CompareExchange(ref stoppingAt, Stopwatch.GetTimestamp(), 0);
                long observed = firstStop == 0 ? stoppingAt : firstStop;
                onStopping?.Invoke(observed);
                TimeSpan remaining = stopTimeout - Stopwatch.GetElapsedTime(observed);
                using CancellationTokenSource stopping = new();
                if (remaining > TimeSpan.Zero)
                {
                    stopping.CancelAfter(remaining);
                }
                else
                {
                    await stopping.CancelAsync().ConfigureAwait(false);
                }

                IReadOnlyList<int> survivors = [];
                try
                {
                    process.Kill(entireProcessTree: true);
                    await process.WaitForExitAsync(stopping.Token).ConfigureAwait(false);
                }
                catch (Exception exception) when (exception is OperationCanceledException or InvalidOperationException or Win32Exception or NotSupportedException or AggregateException)
                {
                    // No renewed wait: exact owned cleanup and reporting share the same allowance, so an unconfirmed stop is reported, never assumed.
                    survivors = Exited(process) ? [] : [processId];
                }

                if (survivors.Count > 0)
                {
                    onStopFailure?.Invoke(survivors);
                }

                cancellationToken.ThrowIfCancellationRequested();
                return new CompositionProcessResult(true, -1, string.Empty, true) { SurvivingProcessIds = survivors };
            }

            Kill(process);
            cancellationToken.ThrowIfCancellationRequested();
            return new CompositionProcessResult(true, -1, string.Empty, true);
        }
        catch
        {
            try
            {
                process.Kill(entireProcessTree: true);
            }
            catch (Exception exception) when (exception is InvalidOperationException or Win32Exception or NotSupportedException or AggregateException)
            {
                // Exact owned cleanup verifies this failure; no stop allowance is renewed here.
            }

            throw;
        }
    }

    private static bool Exited(Process process)
    {
        try
        {
            return process.HasExited;
        }
        catch (Exception exception) when (exception is InvalidOperationException or Win32Exception or NotSupportedException)
        {
            return false;
        }
    }

    private static bool TryStart(Process process, out CompositionProcessStartFailure? failure)
    {
        failure = null;
        try
        {
            bool started = process.Start();
            if (!started)
            {
                failure = new(CompositionProcessStartFailureKind.ReturnedFalse, null);
            }

            return started;
        }
        catch (Exception exception) when (exception is Win32Exception or IOException or InvalidOperationException or PlatformNotSupportedException)
        {
            failure = exception switch
            {
                Win32Exception native => new(CompositionProcessStartFailureKind.Win32, native.NativeErrorCode),
                IOException => new(CompositionProcessStartFailureKind.InputOutput, null),
                InvalidOperationException => new(CompositionProcessStartFailureKind.InvalidOperation, null),
                _ => new(CompositionProcessStartFailureKind.PlatformNotSupported, null),
            };
            return false;
        }
    }

    private static async Task<(string Text, bool Truncated)> ReadBoundedAsync(StreamReader reader, int maximumOutputCharacters, CancellationToken cancellationToken)
    {
        StringBuilder result = new();
        char[] buffer = new char[4096];
        bool truncated = false;
        while (true)
        {
            int read = await reader.ReadAsync(buffer.AsMemory(), cancellationToken).ConfigureAwait(false);
            if (read == 0)
            {
                return (result.ToString(), truncated);
            }

            int accepted = Math.Min(read, maximumOutputCharacters - result.Length);
            if (accepted > 0)
            {
                _ = result.Append(buffer, 0, accepted);
            }

            truncated |= accepted < read;
        }
    }

    private static async Task<string> ReadTailAsync(StreamReader reader, CancellationToken cancellationToken)
    {
        const int maximumCharacters = 4096;
        StringBuilder result = new();
        char[] buffer = new char[1024];
        while (true)
        {
            int read = await reader.ReadAsync(buffer.AsMemory(), cancellationToken).ConfigureAwait(false);
            if (read == 0)
            {
                return result.ToString();
            }

            _ = result.Append(buffer, 0, read);
            if (result.Length > maximumCharacters)
            {
                _ = result.Remove(0, result.Length - maximumCharacters);
            }
        }
    }
}