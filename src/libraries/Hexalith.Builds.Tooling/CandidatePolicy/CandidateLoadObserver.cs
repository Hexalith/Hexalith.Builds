// <copyright file="CandidateLoadObserver.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.CandidatePolicy;

using System.Collections.Concurrent;
using System.IO.Pipes;
using System.Security.Cryptography;
using System.Text;

/// <summary>Corroborates child load notifications against live Linux mappings and retains hashes only in the runner.</summary>
internal sealed class CandidateLoadObserver : IAsyncDisposable
{
    private readonly CancellationTokenSource _stop = new();
    private readonly ConcurrentDictionary<string, byte> _loads = new(StringComparer.Ordinal);
    private readonly Task _listener;
    private readonly string _pipe;

    /// <summary>Initializes a new instance of the <see cref="CandidateLoadObserver"/> class.</summary>
    /// <param name="map">Runner-owned enrollment.</param>
    internal CandidateLoadObserver(CandidateArtifactMap map)
    {
        _pipe = map.Pipe;
        map.Observer = this;
        _listener = ListenAsync(_stop.Token);
    }

    /// <summary>Gets the distinct process observations.</summary>
    internal IEnumerable<string> Loads => _loads.Keys;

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
                if (_loads.Count >= 4096)
                {
                    key = "excess-observations";
                }

                _ = _loads.TryAdd(key, 0);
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

        using FileStream file = File.OpenRead(matches[0]);
        string digest = Convert.ToHexStringLower(SHA256.HashData(file));
        return digest == fields[3] ? id + "+" + entry + "+" + digest : id;
    }
}
