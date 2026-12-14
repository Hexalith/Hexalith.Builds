// <copyright file="CompositionNativeProcessDiscoveryTests.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.ModuleTool.Tests;

using System.Diagnostics;
using System.Globalization;
using System.Text;

using Hexalith.Builds.Tooling.Runtime;

using Shouldly;

using Xunit;

/// <summary>Qualifies real process ownership on supported hosts, including the Windows/macOS environment reader.</summary>
[Collection(nameof(PlatformManifestTestGrouping))]
public sealed class CompositionNativeProcessDiscoveryTests
{
    /// <summary>Both public and private ownership tags preserve independent work during exact removal.</summary>
    /// <param name="privateTag">Whether this is an isolated native execution rather than an owner-wide scan.</param>
    /// <returns>The actual child, owner-service and independent peer observations.</returns>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task NativeTaggedChildRemovalPreservesIndependentPeerAsync(bool privateTag)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsMacOS() && !OperatingSystem.IsLinux())
        {
            Assert.Skip("Native process inspection requires a supported host.");
        }

        string root = CompositionTestFiles.CreateDirectory();
        try
        {
            (_, string docker, string daprHome, _) = await CompositionTestFiles.BuildPortableToolchainAsync(root, TestContext.Current.CancellationToken).ConfigureAwait(true);
            string extension = OperatingSystem.IsWindows() ? ".exe" : string.Empty;
            string owner = CompositionRunPlanFactory.NewRunId();
            string identity = privateTag ? CompositionRunPlanFactory.NewRunId() : owner;
            string peer = CompositionRunPlanFactory.NewRunId();
            Dictionary<string, string> childEnvironment = new() { [CompositionEnvironment.RunId] = owner };
            Dictionary<string, string> peerEnvironment = new() { [CompositionEnvironment.RunId] = peer };
            if (privateTag)
            {
                childEnvironment[NativeTestHandoff._nativeExecutionId] = identity;
                peerEnvironment[NativeTestHandoff._nativeExecutionId] = peer;
            }

            using Process retained = new() { StartInfo = CompositionProcess.CreateStartInfo(Path.Combine(daprHome, ".dapr", "bin", "scheduler" + extension), [], root, new Dictionary<string, string> { [CompositionEnvironment.RunId] = privateTag ? owner : CompositionRunPlanFactory.NewRunId() }) };
            retained.Start().ShouldBeTrue();
            try
            {
                CompositionRunResourceScanner scanner = privateTag ? CompositionRunResourceScanner.CreateNativeScanner() : new(docker);
                using Process child = new() { StartInfo = CompositionProcess.CreateStartInfo(Path.Combine(daprHome, ".dapr", "bin", "placement" + extension), [], root, childEnvironment) };
                using Process independent = new() { StartInfo = CompositionProcess.CreateStartInfo(Path.Combine(daprHome, ".dapr", "bin", "scheduler" + extension), [], root, peerEnvironment) };
                child.Start().ShouldBeTrue();
                independent.Start().ShouldBeTrue();
                try
                {
                    using CancellationTokenSource bound = CancellationTokenSource.CreateLinkedTokenSource(TestContext.Current.CancellationToken);
                    bound.CancelAfter(TimeSpan.FromSeconds(10));
                    IReadOnlyList<int> before = scanner.FindTaggedProcesses(identity, bound.Token).ProcessIds;
                    before.ShouldContain(child.Id);
                    before.ShouldNotContain(independent.Id);
                    before.ShouldNotContain(retained.Id);
                    (IReadOnlyList<int> remaining, _) = await scanner.RemoveTaggedProcessesAsync(identity, bound.Token).ConfigureAwait(true);
                    child.Refresh();
                    child.HasExited.ShouldBeTrue();
                    remaining.ShouldNotContain(child.Id);
                    scanner.FindTaggedProcesses(identity, bound.Token).ProcessIds.ShouldNotContain(child.Id);
                    independent.Refresh();
                    independent.HasExited.ShouldBeFalse();
                    scanner.FindTaggedProcesses(peer, bound.Token).ProcessIds.ShouldContain(independent.Id);
                    retained.Refresh();
                    retained.HasExited.ShouldBeFalse("Private native removal must preserve retained owner services.");
                }
                finally
                {
                    CompositionProcess.Kill(child);
                    CompositionProcess.Kill(independent);
                }
            }
            finally
            {
                CompositionProcess.Kill(retained);
            }
        }
        finally
        {
            CompositionTestFiles.Delete(root);
        }
    }

    /// <summary>Transient unreadable process observations are retried without accepting persistent uncertainty.</summary>
    /// <param name="eventuallyVerified">Whether a later process scan verifies the absence of native work.</param>
    /// <returns>The finite retry and fail-closed observations.</returns>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task NativeRemovalRetriesUnverifiedAbsenceWithinTheStopAllowanceAsync(bool eventuallyVerified)
    {
        int observations = 0;
        CompositionRunResourceScanner scanner = new(string.Empty)
        {
            ProcessDiscoveryOverride = (_, _) => ([], ++observations > 1 && eventuallyVerified),
        };
        using CancellationTokenSource bound = CancellationTokenSource.CreateLinkedTokenSource(TestContext.Current.CancellationToken);
        bound.CancelAfter(TimeSpan.FromSeconds(10));
        Stopwatch elapsed = Stopwatch.StartNew();

        (IReadOnlyList<int> remaining, bool verified) = await scanner.RemoveTaggedProcessesAsync(CompositionRunPlanFactory.NewRunId(), bound.Token).ConfigureAwait(true);

        observations.ShouldBeGreaterThan(1);
        verified.ShouldBe(eventuallyVerified);
        remaining.ShouldBeEmpty();
        elapsed.Elapsed.ShouldBeLessThan(TimeSpan.FromSeconds(10));
        bound.IsCancellationRequested.ShouldBeFalse();
    }

    /// <summary>An unreadable Linux process is excluded as unrelated only when none of its four status UID fields match any current process UID.</summary>
    /// <param name="targetUids">The four tab-separated Real, Effective, Saved, and FS UID fields for the unreadable process.</param>
    /// <param name="expectedVerified">Whether discovery remains verified.</param>
    [Theory]
    [InlineData("0\t0\t0\t0", true)]
    [InlineData("5000\t6000\t7000\t8000", true)]
    [InlineData("1000\t5000\t6000\t7000", false)]
    [InlineData("5000\t1000\t6000\t7000", false)]
    [InlineData("5000\t6000\t1000\t7000", false)]
    [InlineData("5000\t6000\t7000\t1000", false)]
    [InlineData("4000\t5000\t6000\t7000", false)]
    [InlineData("5000\t3000\t6000\t7000", false)]
    [InlineData("5000\t6000\t2000\t7000", false)]
    [InlineData("1000\t2000\t3000\t4000", false)]
    public void LinuxUnauthorizedProcessDiscoveryExcludesOnlyStrictlyDifferentUids(string targetUids, bool expectedVerified)
    {
        string procRoot = CompositionTestFiles.CreateDirectory();
        try
        {
            string runId = CompositionRunPlanFactory.NewRunId();
            int taggedPid = DistinctFakeProcessId(420001);
            int inaccessiblePid = DistinctFakeProcessId(420002, taggedPid);
            WriteProcStatus(procRoot, "self", "Name:\trunner\nState:\tR (running)\nUid:\t1000\t2000\t3000\t4000\n");
            _ = WriteProcEnvironment(procRoot, taggedPid, NativeTestHandoff._nativeExecutionId + "=" + runId + "\0");
            string inaccessibleEnviron = WriteProcEnvironment(procRoot, inaccessiblePid, string.Empty);
            WriteProcStatus(procRoot, inaccessiblePid.ToString(CultureInfo.InvariantCulture), "Name:\tworker\nState:\tS (sleeping)\nUid:\t" + targetUids + "\n");

            CompositionRunResourceScanner scanner = new(string.Empty)
            {
                ProcessEnvironmentVariable = NativeTestHandoff._nativeExecutionId,
                LinuxProcRoot = procRoot,
                LinuxEnvironmentReaderOverride = path => string.Equals(path, inaccessibleEnviron, StringComparison.Ordinal)
                    ? throw new UnauthorizedAccessException("Simulated EACCES on /proc/<pid>/environ.")
                    : File.ReadAllBytes(path),
            };

            (IReadOnlyList<int> processes, bool verified) = scanner.FindLinuxProcesses(runId, TestContext.Current.CancellationToken);

            processes.ShouldBe([taggedPid]);
            verified.ShouldBe(expectedVerified);
        }
        finally
        {
            CompositionTestFiles.Delete(procRoot);
        }
    }

    /// <summary>Missing or malformed target status files fail closed when a Linux process environment cannot be read.</summary>
    /// <param name="fault">The malformed or missing target status condition.</param>
    [Theory]
    [InlineData("missing")]
    [InlineData("exited-race")]
    [InlineData("empty")]
    [InlineData("missing-uid-line")]
    [InlineData("too-few-fields")]
    [InlineData("too-many-fields")]
    [InlineData("non-numeric")]
    [InlineData("negative")]
    [InlineData("duplicate-uid-lines")]
    [InlineData("no-separator")]
    public void LinuxUnauthorizedProcessDiscoveryFailsClosedOnMissingOrMalformedProcessStatus(string fault)
    {
        string procRoot = CompositionTestFiles.CreateDirectory();
        try
        {
            string runId = CompositionRunPlanFactory.NewRunId();
            int inaccessiblePid = DistinctFakeProcessId(420010);
            string processDirectory = Path.Combine(procRoot, inaccessiblePid.ToString(CultureInfo.InvariantCulture));
            WriteProcStatus(procRoot, "self", "Name:\trunner\nState:\tR (running)\nUid:\t1000\t1000\t1000\t1000\n");
            string inaccessibleEnviron = WriteProcEnvironment(procRoot, inaccessiblePid, string.Empty);
            string? targetStatus = BuildFaultyStatus(fault);
            if (targetStatus is not null)
            {
                WriteProcStatus(procRoot, inaccessiblePid.ToString(CultureInfo.InvariantCulture), targetStatus);
            }

            CompositionRunResourceScanner scanner = new(string.Empty)
            {
                ProcessEnvironmentVariable = NativeTestHandoff._nativeExecutionId,
                LinuxProcRoot = procRoot,
                LinuxEnvironmentReaderOverride = path =>
                {
                    if (string.Equals(path, inaccessibleEnviron, StringComparison.Ordinal))
                    {
                        if (fault == "exited-race")
                        {
                            Directory.Delete(processDirectory, recursive: true);
                        }

                        throw new UnauthorizedAccessException("Simulated EACCES on /proc/<pid>/environ.");
                    }

                    return File.ReadAllBytes(path);
                },
            };

            (IReadOnlyList<int> processes, bool verified) = scanner.FindLinuxProcesses(runId, TestContext.Current.CancellationToken);

            processes.ShouldBeEmpty();
            verified.ShouldBeFalse();
        }
        finally
        {
            CompositionTestFiles.Delete(procRoot);
        }
    }

    /// <summary>Missing or malformed current-process status fails closed even when a foreign process reports different UIDs.</summary>
    /// <param name="fault">The malformed or missing self status condition.</param>
    [Theory]
    [InlineData("missing")]
    [InlineData("empty")]
    [InlineData("missing-uid-line")]
    [InlineData("too-few-fields")]
    [InlineData("non-numeric")]
    [InlineData("duplicate-uid-lines")]
    public void LinuxUnauthorizedProcessDiscoveryFailsClosedOnMissingOrMalformedSelfStatus(string fault)
    {
        string procRoot = CompositionTestFiles.CreateDirectory();
        try
        {
            string runId = CompositionRunPlanFactory.NewRunId();
            int inaccessiblePid = DistinctFakeProcessId(420020);
            string? selfStatus = BuildFaultyStatus(fault);
            if (selfStatus is not null)
            {
                WriteProcStatus(procRoot, "self", selfStatus);
            }

            string inaccessibleEnviron = WriteProcEnvironment(procRoot, inaccessiblePid, string.Empty);
            WriteProcStatus(procRoot, inaccessiblePid.ToString(CultureInfo.InvariantCulture), "Name:\tdaemon\nState:\tS (sleeping)\nUid:\t0\t0\t0\t0\n");

            CompositionRunResourceScanner scanner = new(string.Empty)
            {
                ProcessEnvironmentVariable = NativeTestHandoff._nativeExecutionId,
                LinuxProcRoot = procRoot,
                LinuxEnvironmentReaderOverride = path => string.Equals(path, inaccessibleEnviron, StringComparison.Ordinal)
                    ? throw new UnauthorizedAccessException("Simulated EACCES on /proc/<pid>/environ.")
                    : File.ReadAllBytes(path),
            };

            (IReadOnlyList<int> processes, bool verified) = scanner.FindLinuxProcesses(runId, TestContext.Current.CancellationToken);

            processes.ShouldBeEmpty();
            verified.ShouldBeFalse();
        }
        finally
        {
            CompositionTestFiles.Delete(procRoot);
        }
    }

    /// <summary>Real Linux file permissions trigger the same UID verification path through <see cref="CompositionRunResourceScanner.FindTaggedProcesses"/>.</summary>
    /// <param name="targetUids">The four tab-separated UID fields for the unreadable process.</param>
    /// <param name="expectedVerified">Whether discovery remains verified.</param>
    [Theory]
    [InlineData("0\t0\t0\t0", true)]
    [InlineData("1000\t1000\t1000\t1000", false)]
    public void LinuxTaggedProcessDiscoveryUsesRealFilesystemPermissions(string targetUids, bool expectedVerified)
    {
        if (!OperatingSystem.IsLinux())
        {
            Assert.Skip("Real Linux procfs permission checks require Linux.");
            return;
        }

        IReadOnlyList<uint>? hostUids = File.Exists("/proc/self/status")
            ? CompositionRunResourceScanner.TryParseStatusUids(File.ReadAllLines("/proc/self/status"))
            : null;
        if (hostUids is null || hostUids[1] == 0)
        {
            Assert.Skip("Unreadable chmod 000 files require a non-root Linux user.");
        }

        string procRoot = CompositionTestFiles.CreateDirectory();
        string? inaccessibleEnviron = null;
        try
        {
            string runId = CompositionRunPlanFactory.NewRunId();
            int inaccessiblePid = DistinctFakeProcessId(420030);
            WriteProcStatus(procRoot, "self", "Name:\trunner\nState:\tR (running)\nUid:\t1000\t1000\t1000\t1000\n");
            inaccessibleEnviron = WriteProcEnvironment(procRoot, inaccessiblePid, string.Empty);
            File.SetUnixFileMode(inaccessibleEnviron, UnixFileMode.None);
            WriteProcStatus(procRoot, inaccessiblePid.ToString(CultureInfo.InvariantCulture), "Name:\tworker\nState:\tS (sleeping)\nUid:\t" + targetUids + "\n");

            CompositionRunResourceScanner scanner = new(string.Empty)
            {
                ProcessEnvironmentVariable = NativeTestHandoff._nativeExecutionId,
                LinuxProcRoot = procRoot,
            };

            (IReadOnlyList<int> processes, bool verified) = scanner.FindTaggedProcesses(runId, TestContext.Current.CancellationToken);

            processes.ShouldBeEmpty();
            verified.ShouldBe(expectedVerified);
        }
        finally
        {
            if (inaccessibleEnviron is not null && File.Exists(inaccessibleEnviron) && OperatingSystem.IsLinux())
            {
                File.SetUnixFileMode(inaccessibleEnviron, UnixFileMode.UserRead | UnixFileMode.UserWrite);
            }

            CompositionTestFiles.Delete(procRoot);
        }
    }

    private static int DistinctFakeProcessId(int candidate, int? excluded = null)
    {
        int value = candidate;
        while (value == Environment.ProcessId || value == excluded)
        {
            value++;
        }

        return value;
    }

    private static string WriteProcEnvironment(string procRoot, int processId, string content)
    {
        string directory = Path.Combine(procRoot, processId.ToString(CultureInfo.InvariantCulture));
        _ = Directory.CreateDirectory(directory);
        string path = Path.Combine(directory, "environ");
        File.WriteAllBytes(path, Encoding.ASCII.GetBytes(content));
        return path;
    }

    private static void WriteProcStatus(string procRoot, string entryName, string content)
    {
        string directory = Path.Combine(procRoot, entryName);
        _ = Directory.CreateDirectory(directory);
        File.WriteAllText(Path.Combine(directory, "status"), content);
    }

    private static string? BuildFaultyStatus(string fault) => fault switch
    {
        "missing" or "exited-race" => null,
        "empty" => string.Empty,
        "missing-uid-line" => "Name:\tworker\nState:\tS (sleeping)\n",
        "too-few-fields" => "Name:\tworker\nState:\tS (sleeping)\nUid:\t0\t0\t0\n",
        "too-many-fields" => "Name:\tworker\nState:\tS (sleeping)\nUid:\t0\t0\t0\t0\t0\n",
        "non-numeric" => "Name:\tworker\nState:\tS (sleeping)\nUid:\t0\troot\t0\t0\n",
        "negative" => "Name:\tworker\nState:\tS (sleeping)\nUid:\t-1\t0\t0\t0\n",
        "duplicate-uid-lines" => "Name:\tworker\nState:\tS (sleeping)\nUid:\t0\t0\t0\t0\nUid:\t0\t0\t0\t0\n",
        "no-separator" => "Name:\tworker\nState:\tS (sleeping)\nUid:0\t0\t0\t0\n",
        _ => throw new ArgumentOutOfRangeException(nameof(fault)),
    };
}
