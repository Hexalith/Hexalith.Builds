// <copyright file="CandidateLoadObserver.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.CandidatePolicy;

using System.Collections.Concurrent;
using System.IO.Pipes;
using System.Security.Cryptography;
using System.Text;

using Hexalith.Builds.Tooling.Runtime;

/// <summary>Corroborates child load notifications against live Linux mappings and retains hashes only in the runner.</summary>
internal sealed class CandidateLoadObserver : IAsyncDisposable
{
    private readonly CancellationTokenSource _stop = new();
    private readonly ConcurrentDictionary<string, byte> _loads = new(StringComparer.Ordinal);
    private readonly Task _listener;
    private readonly string _pipe;
    private readonly ConcurrentDictionary<string, (int Pid, string Hash)> _entries = new(StringComparer.Ordinal);
    private readonly ConcurrentDictionary<string, (int Pid, string Hash)> _preflightEntries = new(StringComparer.Ordinal);
    private readonly ConcurrentDictionary<string, byte> _preflightLoads = new(StringComparer.Ordinal);
    private readonly string _workspace;
    private readonly bool _capture;

    /// <summary>Initializes a new instance of the <see cref="CandidateLoadObserver"/> class.</summary>
    /// <param name="map">Runner-owned enrollment.</param>
    internal CandidateLoadObserver(CandidateArtifactMap map)
    {
        _pipe = map.Pipe;
        _workspace = Path.GetDirectoryName(map.DirectoryPath)!;
        _capture = map.CaptureEntries;
        map.Observer = this;
        _listener = ListenAsync(_stop.Token);
    }

    /// <summary>Gets the distinct process observations.</summary>
    internal IEnumerable<string> Loads => _loads.Keys;

    /// <summary>Gets or sets the exact run-scoped discovery process.</summary>
    internal int ClientPid { get; set; }

    /// <summary>Gets or sets a value indicating whether only the validation host and its reader are running.</summary>
    internal bool Preflight { get; set; }

    /// <summary>Gets the command line measured from the running test process.</summary>
    internal string[]? Invocation { get; private set; }

    /// <summary>Gets the original report digest observed while the measured child was still running.</summary>
    internal string? ReportDigest { get; private set; }

    /// <inheritdoc />
    public async ValueTask DisposeAsync()
    {
        await _stop.CancelAsync().ConfigureAwait(false);
        try
        {
#pragma warning disable VSTHRD003 // Owned listener started by the constructor and independent of the caller context.
            await _listener.ConfigureAwait(false);
#pragma warning restore VSTHRD003
        }
        catch (OperationCanceledException) when (_stop.IsCancellationRequested)
        {
            // Normal stop while awaiting the next consumer.
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException)
        {
            _ = _loads.TryAdd("listener-unavailable", 0);
        }
        finally
        {
            _stop.Dispose();
        }
    }

    /// <summary>Verifies that preflight used the same bytes and did not supply a missing live observation.</summary>
    /// <param name="hostPid">Actual composition process.</param>
    /// <param name="model">Runner-selected AppHost entry.</param>
    /// <exception cref="CandidatePolicyException">Foreign or uncorroborated process.</exception>
    internal void VerifyHost(int hostPid, string model)
    {
        if (_entries.GetValueOrDefault(model).Pid != hostPid)
        {
            throw CandidatePolicyException.Artifact(model);
        }

        foreach ((string name, (int pid, string hash)) in _preflightEntries)
        {
            (int current, string identity) = _entries.GetValueOrDefault(name);
            if (pid == current || identity != hash)
            {
                throw CandidatePolicyException.Artifact(name);
            }
        }

        if (_preflightLoads.Keys.FirstOrDefault(key => !_loads.ContainsKey(key)) is { } missing)
        {
            throw CandidatePolicyException.Artifact(missing.Split('+')[0]);
        }
    }

    /// <summary>Gets the measured managed entries for reconciliation with independent support pins.</summary>
    /// <param name="nativePid">Launched native process.</param>
    /// <param name="test">Enrolled entry name.</param>
    /// <returns>Observed entry hashes.</returns>
    /// <exception cref="CandidatePolicyException">The client or suite identity is unavailable.</exception>
    internal Dictionary<string, string> Entries(int nativePid, string test)
    {
        if (nativePid <= 0 || _entries.GetValueOrDefault(test).Pid != nativePid || Invocation is null || ReportDigest is null)
        {
            throw CandidatePolicyException.Artifact(test, "candidate-report-origin-required");
        }

        bool missingClient = ClientPid <= 0 || _entries.GetValueOrDefault("Hexalith.McpCli").Pid != ClientPid;
        return missingClient
            ? throw CandidatePolicyException.Artifact("Hexalith.McpCli")
            : _entries.ToDictionary(p => p.Key, p => p.Value.Hash, StringComparer.Ordinal);
    }

    private async Task ListenAsync(CancellationToken token)
    {
        NamedPipeServerStream pipe = new(_pipe, PipeDirection.InOut, 1, PipeTransmissionMode.Byte, PipeOptions.Asynchronous | PipeOptions.CurrentUserOnly);
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable lifetime = pipe.ConfigureAwait(false);
        while (!token.IsCancellationRequested)
        {
            await pipe.WaitForConnectionAsync(token).ConfigureAwait(false);
            using CancellationTokenSource bound = CancellationTokenSource.CreateLinkedTokenSource(token);
            bound.CancelAfter(TimeSpan.FromSeconds(5));
            try
            {
                byte[] payload = new byte[1024];
                await pipe.ReadExactlyAsync(payload, bound.Token).ConfigureAwait(false);
                string[] fields = Encoding.UTF8.GetString(payload).TrimEnd('\0').Split('+');
                string key = Measure(fields);
                ConcurrentDictionary<string, byte> loads = _capture && Preflight ? _preflightLoads : _loads;
                if (loads.Count >= 4096)
                {
                    key = "excess-observations";
                }

                if (key.Length != 0)
                {
                    _ = loads.TryAdd(key, 0);
                }

                await pipe.WriteAsync(new byte[] { 1 }, bound.Token).ConfigureAwait(false);
            }
            catch (Exception exception) when (exception is IOException or UnauthorizedAccessException or OperationCanceledException)
            {
                _ = _loads.TryAdd("observation-unavailable", 0);
            }
            finally
            {
                pipe.Disconnect();
            }
        }
    }

    private string Measure(string[] fields)
    {
        if (fields.Length != 4 || !int.TryParse(fields[0], System.Globalization.CultureInfo.InvariantCulture, out int pid) || pid <= 0)
        {
            return "invalid-observation";
        }

        string process = "/proc/" + fields[0];
        string id = fields[1];
        string entry = fields[2];
        if (!File.ReadAllText(Path.Combine(process, "environ")).Split('\0').Contains("HEXALITH_ARTIFACT_OBSERVATIONS=" + _pipe, StringComparer.Ordinal))
        {
            return id;
        }

        if (_capture && id == "report" && fields[3] == "closing")
        {
            if (_entries.GetValueOrDefault(entry).Pid != pid || Invocation is null || ReportDigest is not null)
            {
                return entry;
            }

            string path = Path.Combine(_workspace, "native-tests", "native.trx");
            if (!SelectedNativeTestReport.IsOwnedRegularPath(path, _workspace))
            {
                return entry;
            }

            using FileStream report = SelectedNativeTestReport.OpenWithoutBlocking(path);
            if (!report.CanSeek || report.Length is <= 0 or > SelectedNativeTestReport.MaximumBytes)
            {
                return entry;
            }

            byte[] bytes = new byte[checked((int)report.Length)];
            report.ReadExactly(bytes);
            ReportDigest = Convert.ToHexStringLower(SHA256.HashData(bytes));
            return string.Empty;
        }

        string[] paths =
        [
            .. File.ReadLines(Path.Combine(process, "maps"))
            .Where(line => line.Contains('/', StringComparison.Ordinal))
            .Select(line => line[line.IndexOf('/', StringComparison.Ordinal)..]).Distinct(StringComparer.Ordinal),
        ];
        string[] matches = [.. paths.Where(path => Path.GetFileName(path) == id + ".dll")];
        if (matches.Length != 1 || !paths.Any(path => Path.GetFileName(path) == entry + ".dll"))
        {
            return id;
        }

        if (_capture)
        {
            string[] entries = [.. paths.Where(path => Path.GetFileName(path) == entry + ".dll")];
            if (entries.Length != 1)
            {
                return id;
            }

            string[] command = File.ReadAllText(Path.Combine(process, "cmdline")).TrimEnd('\0').Split('\0');
            if (command.Length == 0 || !(Path.GetFileName(command[0]) == entry
                || (command.Length >= 2 && Path.GetFileName(command[0]) == "dotnet" && (command[1] == entries[0]
                    || (command.Length >= 3 && command[1] == "exec" && command[2] == entries[0])))))
            {
                return id;
            }

            if (entry == "Hexalith.McpCli" && (command is not [_, _, "modules", "--strict"]
                || entries[0] != Path.Combine(_workspace, "tools", "mcpcli", "bin", entry, "release", entry + ".dll")))
            {
                return id;
            }

            using FileStream body = File.OpenRead(entries[0]);
            string identity = "sha256:" + Convert.ToHexStringLower(SHA256.HashData(body));
            if ((Preflight ? _preflightEntries : _entries).GetOrAdd(entry, (pid, identity)) != (pid, identity))
            {
                return id;
            }

            if (File.ReadAllText(Path.Combine(process, "environ")).Split('\0').Contains("HEXALITH_CANDIDATE_INSPECT_REPORT=" + entry, StringComparer.Ordinal))
            {
                command[0] = Path.GetFileName(command[0]);
                Invocation = command;
            }
        }

        using FileStream file = File.OpenRead(matches[0]);
        string digest = Convert.ToHexStringLower(SHA256.HashData(file));
        return digest == fields[3] ? id + "+" + entry + "+" + digest : id;
    }
}