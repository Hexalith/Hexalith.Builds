[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [string] $RepositoryRoot,

    [Parameter(Mandatory = $true, Position = 1)]
    [string] $CatalogPath,

    # Exact repository-relative paths of tracked standalone probe projects that
    # deliberately restore published package versions outside the consumer build
    # graph. Entries may also be semicolon-separated because `pwsh -File` cannot
    # bind arrays. Every entry must name a tracked consumer MSBuild file.
    [string[]] $ExcludedPath = @()
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Stop-Validation {
    param(
        [Parameter(Mandatory = $true)]
        [System.Collections.Generic.List[string]] $Failures
    )

    [Console]::Error.WriteLine("Consumer package authority validation failed with $($Failures.Count) error(s):")
    foreach ($failure in $Failures) {
        [Console]::Error.WriteLine("- $failure")
    }

    exit 1
}

function Resolve-ExistingPath {
    param(
        [Parameter(Mandatory = $true)]
        [string] $Path,

        [Parameter(Mandatory = $true)]
        [string] $Description,

        [Parameter(Mandatory = $true)]
        [ValidateSet('Container', 'Leaf')]
        [string] $PathType
    )

    try {
        $resolved = Resolve-Path -LiteralPath $Path -ErrorAction Stop
    }
    catch {
        throw "$Description was not found: $Path"
    }

    if (-not (Test-Path -LiteralPath $resolved.ProviderPath -PathType $PathType)) {
        throw "$Description has the wrong path type: $Path"
    }

    return $resolved.ProviderPath
}

function Read-XmlFile {
    param(
        [Parameter(Mandatory = $true)]
        [string] $Path
    )

    try {
        [xml] $xml = Get-Content -LiteralPath $Path -Raw -ErrorAction Stop
        if ($null -eq $xml -or $null -eq $xml.DocumentElement) {
            throw 'The XML document is empty.'
        }
        return $xml
    }
    catch {
        throw "'$Path' is not valid XML. $($_.Exception.GetBaseException().Message)"
    }
}

function Expand-WrapperImportExpression {
    param(
        [Parameter(Mandatory = $true)]
        [AllowEmptyString()]
        [string] $Expression,

        [Parameter(Mandatory = $true)]
        [hashtable] $Properties,

        [Parameter(Mandatory = $true)]
        [string] $WrapperDirectory
    )

    $expanded = $Expression
    for ($depth = 0; $depth -lt 8; $depth++) {
        $previous = $expanded
        $expanded = [regex]::Replace($expanded, '\$\(([A-Za-z_][A-Za-z0-9_.-]*)\)', {
            param($propertyMatch)
            $propertyName = $propertyMatch.Groups[1].Value
            if ($propertyName -ieq 'MSBuildThisFileDirectory') {
                return $WrapperDirectory + [IO.Path]::DirectorySeparatorChar
            }

            if ($Properties.ContainsKey($propertyName)) {
                return [string] $Properties[$propertyName]
            }

            return $propertyMatch.Value
        })
        if ($expanded -ceq $previous) {
            break
        }
    }

    return $expanded
}

function Get-ConsumerXmlFiles {
    param(
        [Parameter(Mandatory = $true)]
        [string] $Root
    )

    if ($null -ne (Get-Command git -ErrorAction SilentlyContinue)) {
        $trackedPaths = @(& git -C $Root ls-files -- '*.csproj' '*.props' '*.targets' 2>$null)
        if ($LASTEXITCODE -eq 0) {
            return @(
                $trackedPaths |
                    Where-Object { -not [string]::IsNullOrWhiteSpace($_) } |
                    ForEach-Object { Join-Path $Root $_ }
            )
        }
    }

    return @(
        Get-ChildItem -LiteralPath $Root -Recurse -File |
            Where-Object {
                $_.Extension -in @('.csproj', '.props', '.targets') -and
                $_.FullName -notmatch '[\\/](?:bin|obj|\.git|references)[\\/]'
            } |
            Select-Object -ExpandProperty FullName
    )
}

function Invoke-JsonEvaluation {
    param(
        [Parameter(Mandatory = $true)]
        [string] $Executable,

        [Parameter(Mandatory = $true)]
        [string[]] $Arguments,

        [Parameter(Mandatory = $true)]
        [string] $Description,

        [ValidateRange(1, 3600)]
        [int] $TimeoutSeconds = 60,

        [ValidateRange(1, 60)]
        [int] $DrainTimeoutSeconds = 5,

        [ValidateRange(1024, 67108864)]
        [int] $MaxStdoutBytes = 8388608,

        [ValidateRange(1024, 16777216)]
        [int] $MaxStderrBytes = 65536,

        [ValidateRange(256, 65536)]
        [int] $MaxDiagnosticChars = 16384
    )

    if (-not ('Hexalith.Builds.ConsumerAuthority.ProcessRunner' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace Hexalith.Builds.ConsumerAuthority
{
    public sealed class ProcessResult
    {
        public int ExitCode { get; set; }
        public string Stdout { get; set; } = string.Empty;
        public string Stderr { get; set; } = string.Empty;
        public bool StdoutExceeded { get; set; }
        public bool StdoutTruncated { get; set; }
        public bool StderrTruncated { get; set; }
        public long StdoutTotalBytes { get; set; }
        public long StderrTotalBytes { get; set; }
        public bool TimedOut { get; set; }
        public bool DrainTimedOut { get; set; }
    }

    public static class ProcessRunner
    {
        private const int SIGKILL = 9;
        private const int ESRCH = 3;
        private const int JobObjectExtendedLimitInformation = 9;
        private const uint JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000u;

        [DllImport("libc", SetLastError = true)]
        private static extern int kill(int pid, int sig);

        [DllImport("libc")]
        private static extern int getpgrp();

        [StructLayout(LayoutKind.Sequential)]
        private struct JOBOBJECT_BASIC_LIMIT_INFORMATION
        {
            public long PerProcessUserTimeLimit;
            public long PerJobUserTimeLimit;
            public uint LimitFlags;
            public UIntPtr MinimumWorkingSetSize;
            public UIntPtr MaximumWorkingSetSize;
            public uint ActiveProcessLimit;
            public UIntPtr Affinity;
            public uint PriorityClass;
            public uint SchedulingClass;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct IO_COUNTERS
        {
            public ulong ReadOperationCount;
            public ulong WriteOperationCount;
            public ulong OtherOperationCount;
            public ulong ReadTransferCount;
            public ulong WriteTransferCount;
            public ulong OtherTransferCount;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        {
            public JOBOBJECT_BASIC_LIMIT_INFORMATION BasicLimitInformation;
            public IO_COUNTERS IoInfo;
            public UIntPtr ProcessMemoryLimit;
            public UIntPtr JobMemoryLimit;
            public UIntPtr PeakProcessMemoryUsed;
            public UIntPtr PeakJobMemoryUsed;
        }

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern IntPtr CreateJobObjectW(IntPtr lpJobAttributes, string lpName);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool SetInformationJobObject(
            IntPtr hJob,
            int infoType,
            ref JOBOBJECT_EXTENDED_LIMIT_INFORMATION lpJobObjectInfo,
            uint cbJobObjectInfoLength);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool AssignProcessToJobObject(IntPtr hJob, IntPtr hProcess);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool TerminateJobObject(IntPtr hJob, uint uExitCode);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool CloseHandle(IntPtr hObject);

        private sealed class BoundedHeadResult
        {
            public byte[] Bytes { get; set; } = Array.Empty<byte>();
            public long TotalBytesRead { get; set; }
            public bool Exceeded { get; set; }
        }

        private sealed class BoundedTailResult
        {
            public byte[] Bytes { get; set; } = Array.Empty<byte>();
            public long TotalBytesRead { get; set; }
            public bool Truncated { get; set; }
        }

        public static string FormatDiagnosticTail(string text, int maxChars, bool streamTruncated, long totalBytes)
        {
            if (string.IsNullOrEmpty(text))
            {
                return string.Empty;
            }

            if (!streamTruncated && text.Length <= maxChars)
            {
                return text;
            }

            string prefix = streamTruncated
                ? "[truncated; total " + totalBytes.ToString(CultureInfo.InvariantCulture) + " bytes]\n"
                : "[truncated; total " + text.Length.ToString(CultureInfo.InvariantCulture) + " chars]\n";

            if (maxChars <= prefix.Length)
            {
                return text.Substring(Math.Max(0, text.Length - maxChars));
            }

            int tailLength = Math.Min(text.Length, maxChars - prefix.Length);
            return prefix + text.Substring(text.Length - tailLength);
        }

        public static ProcessResult Run(
            string executable,
            string[] arguments,
            int timeoutMilliseconds,
            int drainTimeoutMilliseconds,
            int maxStdoutBytes,
            int maxStderrBytes,
            int maxDiagnosticChars)
        {
            bool isLinux = RuntimeInformation.IsOSPlatform(OSPlatform.Linux);
            bool isWindows = RuntimeInformation.IsOSPlatform(OSPlatform.Windows);
            string setsidPath = isLinux ? FindSetsidPath() : null;
            bool useLinuxProcessGroup = setsidPath != null;

            ProcessStartInfo startInfo = new ProcessStartInfo();
            startInfo.UseShellExecute = false;
            startInfo.RedirectStandardOutput = true;
            startInfo.RedirectStandardError = true;
            startInfo.StandardOutputEncoding = new UTF8Encoding(false);
            startInfo.StandardErrorEncoding = new UTF8Encoding(false);
            startInfo.CreateNoWindow = true;

            if (useLinuxProcessGroup)
            {
                startInfo.FileName = setsidPath;
                startInfo.ArgumentList.Add("--");
                startInfo.ArgumentList.Add(executable);
            }
            else
            {
                startInfo.FileName = executable;
            }

            if (arguments != null)
            {
                foreach (string argument in arguments)
                {
                    startInfo.ArgumentList.Add(argument);
                }
            }

            IntPtr windowsJobHandle = IntPtr.Zero;
            using (Process process = new Process())
            {
                process.StartInfo = startInfo;
                if (isWindows)
                {
                    windowsJobHandle = TryCreateKillOnCloseJob();
                }

                int processId = 0;
                bool started = false;
                bool completedCleanly = false;
                CancellationTokenSource waitCts = new CancellationTokenSource();
                CancellationTokenSource readCts = new CancellationTokenSource();
                Task<BoundedHeadResult> stdoutTask = null;
                Task<BoundedTailResult> stderrTask = null;

                try
                {
                    if (!process.Start())
                    {
                        throw new IOException("The evaluator process did not start.");
                    }

                    started = true;
                    processId = process.Id;

                    if (windowsJobHandle != IntPtr.Zero)
                    {
                        try
                        {
                            if (!AssignProcessToJobObject(windowsJobHandle, process.Handle))
                            {
                                CloseHandle(windowsJobHandle);
                                windowsJobHandle = IntPtr.Zero;
                            }
                        }
                        catch
                        {
                            CloseHandle(windowsJobHandle);
                            windowsJobHandle = IntPtr.Zero;
                        }
                    }

                    int stdoutOverflowFlag = 0;
                    stdoutTask = ReadBoundedHeadAsync(
                        process.StandardOutput.BaseStream,
                        maxStdoutBytes,
                        delegate
                        {
                            if (Interlocked.Exchange(ref stdoutOverflowFlag, 1) == 0)
                            {
                                try
                                {
                                    waitCts.Cancel();
                                }
                                catch (ObjectDisposedException)
                                {
                                }
                            }
                        },
                        readCts.Token);

                    stderrTask = ReadBoundedTailAsync(
                        process.StandardError.BaseStream,
                        maxStderrBytes,
                        readCts.Token);

                    bool exited = false;
                    using (CancellationTokenSource timeoutCts = new CancellationTokenSource(timeoutMilliseconds))
                    using (CancellationTokenSource linkedWaitCts = CancellationTokenSource.CreateLinkedTokenSource(waitCts.Token, timeoutCts.Token))
                    {
                        try
                        {
                            process.WaitForExitAsync(linkedWaitCts.Token).GetAwaiter().GetResult();
                            exited = true;
                        }
                        catch (OperationCanceledException)
                        {
                            exited = false;
                        }
                    }

                    int diagnosticMaxBytes = Math.Max(4096, Math.Min(maxStdoutBytes, maxDiagnosticChars * 4));

                    if (Volatile.Read(ref stdoutOverflowFlag) != 0)
                    {
                        TerminateOwnedProcesses(process, processId, useLinuxProcessGroup, windowsJobHandle, drainTimeoutMilliseconds);
                        SettleReaders(stdoutTask, stderrTask, readCts, Math.Min(drainTimeoutMilliseconds, 2000));
                        return BuildFailureResult(stdoutTask, stderrTask, diagnosticMaxBytes, true, false, false);
                    }

                    if (!exited)
                    {
                        TerminateOwnedProcesses(process, processId, useLinuxProcessGroup, windowsJobHandle, drainTimeoutMilliseconds);
                        SettleReaders(stdoutTask, stderrTask, readCts, Math.Min(drainTimeoutMilliseconds, 2000));
                        return BuildFailureResult(stdoutTask, stderrTask, diagnosticMaxBytes, false, true, false);
                    }

                    bool drained = false;
                    using (CancellationTokenSource drainTimeoutCts = new CancellationTokenSource(drainTimeoutMilliseconds))
                    using (CancellationTokenSource linkedDrainCts = CancellationTokenSource.CreateLinkedTokenSource(waitCts.Token, drainTimeoutCts.Token))
                    {
                        try
                        {
                            Task.WhenAll(stdoutTask, stderrTask).WaitAsync(linkedDrainCts.Token).GetAwaiter().GetResult();
                            drained = true;
                        }
                        catch (OperationCanceledException)
                        {
                            drained = false;
                        }
                    }

                    if (Volatile.Read(ref stdoutOverflowFlag) != 0 ||
                        (stdoutTask.Status == TaskStatus.RanToCompletion && stdoutTask.Result.Exceeded))
                    {
                        TerminateOwnedProcesses(process, processId, useLinuxProcessGroup, windowsJobHandle, drainTimeoutMilliseconds);
                        SettleReaders(stdoutTask, stderrTask, readCts, Math.Min(drainTimeoutMilliseconds, 2000));
                        return BuildFailureResult(stdoutTask, stderrTask, diagnosticMaxBytes, true, false, false);
                    }

                    if (!drained)
                    {
                        TerminateOwnedProcesses(process, processId, useLinuxProcessGroup, windowsJobHandle, drainTimeoutMilliseconds);
                        SettleReaders(stdoutTask, stderrTask, readCts, Math.Min(drainTimeoutMilliseconds, 2000));
                        return BuildFailureResult(stdoutTask, stderrTask, diagnosticMaxBytes, false, false, true);
                    }

                    BoundedHeadResult stdoutResult = stdoutTask.Result;
                    BoundedTailResult stderrResult = stderrTask.Result;
                    int exitCode = process.ExitCode;
                    completedCleanly = exitCode == 0;

                    return new ProcessResult
                    {
                        ExitCode = exitCode,
                        Stdout = DecodeUtf8(stdoutResult.Bytes, false),
                        Stderr = DecodeUtf8(stderrResult.Bytes, stderrResult.Truncated),
                        StdoutExceeded = false,
                        StdoutTruncated = false,
                        StderrTruncated = stderrResult.Truncated,
                        StdoutTotalBytes = stdoutResult.TotalBytesRead,
                        StderrTotalBytes = stderrResult.TotalBytesRead,
                        TimedOut = false,
                        DrainTimedOut = false,
                    };
                }
                finally
                {
                    if (started && !completedCleanly)
                    {
                        TerminateOwnedProcesses(process, processId, useLinuxProcessGroup, windowsJobHandle, drainTimeoutMilliseconds);
                    }
                    else if (completedCleanly && windowsJobHandle != IntPtr.Zero)
                    {
                        TryClearKillOnCloseJob(windowsJobHandle);
                    }

                    if (stdoutTask != null && stderrTask != null)
                    {
                        SettleReaders(stdoutTask, stderrTask, readCts, 1000);
                    }

                    readCts.Dispose();
                    waitCts.Dispose();

                    if (windowsJobHandle != IntPtr.Zero)
                    {
                        CloseHandle(windowsJobHandle);
                    }
                }
            }
        }

        private static string FindSetsidPath()
        {
            if (File.Exists("/usr/bin/setsid"))
            {
                return "/usr/bin/setsid";
            }

            if (File.Exists("/bin/setsid"))
            {
                return "/bin/setsid";
            }

            return null;
        }

        private static IntPtr TryCreateKillOnCloseJob()
        {
            IntPtr job = CreateJobObjectW(IntPtr.Zero, null);
            if (job == IntPtr.Zero)
            {
                return IntPtr.Zero;
            }

            JOBOBJECT_EXTENDED_LIMIT_INFORMATION info = new JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            uint length = (uint)Marshal.SizeOf(typeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION));
            if (!SetInformationJobObject(job, JobObjectExtendedLimitInformation, ref info, length))
            {
                CloseHandle(job);
                return IntPtr.Zero;
            }

            return job;
        }

        private static void TryClearKillOnCloseJob(IntPtr job)
        {
            try
            {
                JOBOBJECT_EXTENDED_LIMIT_INFORMATION info = new JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
                info.BasicLimitInformation.LimitFlags = 0u;
                uint length = (uint)Marshal.SizeOf(typeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION));
                SetInformationJobObject(job, JobObjectExtendedLimitInformation, ref info, length);
            }
            catch
            {
            }
        }

        private static void TerminateOwnedProcesses(
            Process process,
            int processId,
            bool useLinuxProcessGroup,
            IntPtr windowsJobHandle,
            int waitMilliseconds)
        {
            bool linuxGroupSignaled = false;
            if (useLinuxProcessGroup && processId > 1 && processId != getpgrp())
            {
                if (kill(-processId, SIGKILL) == 0)
                {
                    linuxGroupSignaled = true;
                }
            }

            if (windowsJobHandle != IntPtr.Zero)
            {
                try
                {
                    TerminateJobObject(windowsJobHandle, 1u);
                }
                catch
                {
                }
            }

            try
            {
                if (!process.HasExited)
                {
                    process.Kill(true);
                }
            }
            catch
            {
            }

            try
            {
                if (!process.HasExited)
                {
                    process.WaitForExit(waitMilliseconds);
                }
            }
            catch
            {
            }

            if (useLinuxProcessGroup && processId > 1 && processId != getpgrp())
            {
                if (kill(-processId, SIGKILL) == 0)
                {
                    linuxGroupSignaled = true;
                }

                if (linuxGroupSignaled)
                {
                    Stopwatch stopwatch = Stopwatch.StartNew();
                    while (stopwatch.ElapsedMilliseconds < 2000)
                    {
                        if (kill(-processId, 0) != 0 && Marshal.GetLastWin32Error() == ESRCH)
                        {
                            break;
                        }

                        Thread.Sleep(25);
                        kill(-processId, SIGKILL);
                    }
                }
            }
        }

        private static void SettleReaders(
            Task<BoundedHeadResult> stdoutTask,
            Task<BoundedTailResult> stderrTask,
            CancellationTokenSource readCts,
            int waitMilliseconds)
        {
            Task all = Task.WhenAll(stdoutTask, stderrTask);
            try
            {
                if (!all.Wait(waitMilliseconds))
                {
                    try
                    {
                        readCts.Cancel();
                    }
                    catch (ObjectDisposedException)
                    {
                    }

                    all.Wait(500);
                }
            }
            catch
            {
            }
        }

        private static ProcessResult BuildFailureResult(
            Task<BoundedHeadResult> stdoutTask,
            Task<BoundedTailResult> stderrTask,
            int diagnosticMaxBytes,
            bool stdoutExceeded,
            bool timedOut,
            bool drainTimedOut)
        {
            BoundedHeadResult stdoutResult = stdoutTask.Status == TaskStatus.RanToCompletion
                ? stdoutTask.Result
                : new BoundedHeadResult();
            BoundedTailResult stderrResult = stderrTask.Status == TaskStatus.RanToCompletion
                ? stderrTask.Result
                : new BoundedTailResult();

            return new ProcessResult
            {
                ExitCode = -1,
                Stdout = DecodeUtf8Tail(stdoutResult.Bytes, diagnosticMaxBytes),
                Stderr = DecodeUtf8(stderrResult.Bytes, stderrResult.Truncated),
                StdoutExceeded = stdoutExceeded,
                StdoutTruncated = stdoutExceeded || stdoutResult.Bytes.Length > diagnosticMaxBytes,
                StderrTruncated = stderrResult.Truncated,
                StdoutTotalBytes = stdoutResult.TotalBytesRead,
                StderrTotalBytes = stderrResult.TotalBytesRead,
                TimedOut = timedOut,
                DrainTimedOut = drainTimedOut,
            };
        }

        private static async Task<BoundedHeadResult> ReadBoundedHeadAsync(
            Stream stream,
            int maxBytes,
            Action onExceeded,
            CancellationToken cancellationToken)
        {
            byte[] chunk = new byte[8192];
            long totalBytes = 0;
            bool exceeded = false;
            using (MemoryStream buffer = new MemoryStream())
            {
                try
                {
                    while (true)
                    {
                        int read = await stream.ReadAsync(chunk, 0, chunk.Length, cancellationToken).ConfigureAwait(false);
                        if (read == 0)
                        {
                            break;
                        }

                        totalBytes += read;
                        if (buffer.Length < maxBytes)
                        {
                            int toCopy = (int)Math.Min(read, maxBytes - buffer.Length);
                            buffer.Write(chunk, 0, toCopy);
                        }

                        if (totalBytes > maxBytes)
                        {
                            exceeded = true;
                            onExceeded();
                            break;
                        }
                    }
                }
                catch (OperationCanceledException)
                {
                }
                catch (ObjectDisposedException)
                {
                }
                catch (IOException)
                {
                }

                return new BoundedHeadResult
                {
                    Bytes = buffer.ToArray(),
                    TotalBytesRead = totalBytes,
                    Exceeded = exceeded,
                };
            }
        }

        private static async Task<BoundedTailResult> ReadBoundedTailAsync(
            Stream stream,
            int maxBytes,
            CancellationToken cancellationToken)
        {
            byte[] chunk = new byte[8192];
            byte[] ring = null;
            int writePos = 0;
            long totalBytes = 0;
            bool truncated = false;
            using (MemoryStream smallBuffer = new MemoryStream())
            {
                try
                {
                    while (true)
                    {
                        int read = await stream.ReadAsync(chunk, 0, chunk.Length, cancellationToken).ConfigureAwait(false);
                        if (read == 0)
                        {
                            break;
                        }

                        totalBytes += read;
                        if (!truncated && smallBuffer.Length + read <= maxBytes)
                        {
                            smallBuffer.Write(chunk, 0, read);
                            continue;
                        }

                        if (ring == null)
                        {
                            ring = new byte[maxBytes];
                            byte[] existing = smallBuffer.ToArray();
                            Buffer.BlockCopy(existing, 0, ring, 0, existing.Length);
                            writePos = existing.Length;
                            smallBuffer.SetLength(0);
                        }

                        truncated = true;
                        if (read >= maxBytes)
                        {
                            Buffer.BlockCopy(chunk, read - maxBytes, ring, 0, maxBytes);
                            writePos = 0;
                        }
                        else
                        {
                            int firstPart = Math.Min(read, maxBytes - writePos);
                            Buffer.BlockCopy(chunk, 0, ring, writePos, firstPart);
                            writePos = (writePos + firstPart) % maxBytes;
                            int secondPart = read - firstPart;
                            if (secondPart > 0)
                            {
                                Buffer.BlockCopy(chunk, firstPart, ring, 0, secondPart);
                                writePos = secondPart;
                            }
                        }
                    }
                }
                catch (OperationCanceledException)
                {
                }
                catch (ObjectDisposedException)
                {
                }
                catch (IOException)
                {
                }

                byte[] finalBytes;
                if (!truncated)
                {
                    finalBytes = smallBuffer.ToArray();
                }
                else
                {
                    finalBytes = new byte[maxBytes];
                    int firstLength = maxBytes - writePos;
                    Buffer.BlockCopy(ring, writePos, finalBytes, 0, firstLength);
                    if (writePos > 0)
                    {
                        Buffer.BlockCopy(ring, 0, finalBytes, firstLength, writePos);
                    }
                }

                return new BoundedTailResult
                {
                    Bytes = finalBytes,
                    TotalBytesRead = totalBytes,
                    Truncated = truncated,
                };
            }
        }

        private static string DecodeUtf8(byte[] bytes, bool skipLeadingContinuation)
        {
            if (bytes == null || bytes.Length == 0)
            {
                return string.Empty;
            }

            int start = 0;
            if (skipLeadingContinuation)
            {
                while (start < bytes.Length && (bytes[start] & 0xC0) == 0x80)
                {
                    start++;
                }
            }
            else if (bytes.Length >= 3 && bytes[0] == 0xEF && bytes[1] == 0xBB && bytes[2] == 0xBF)
            {
                start = 3;
            }

            return new UTF8Encoding(false, false).GetString(bytes, start, bytes.Length - start);
        }

        private static string DecodeUtf8Tail(byte[] bytes, int maxBytesToDecode)
        {
            if (bytes == null || bytes.Length == 0)
            {
                return string.Empty;
            }

            if (bytes.Length <= maxBytesToDecode)
            {
                return DecodeUtf8(bytes, false);
            }

            int start = bytes.Length - maxBytesToDecode;
            while (start < bytes.Length && (bytes[start] & 0xC0) == 0x80)
            {
                start++;
            }

            return new UTF8Encoding(false, false).GetString(bytes, start, bytes.Length - start);
        }
    }
}
'@
    }

    # Drain both streams concurrently with strict deadlines and storage bounds:
    # diagnostics must never enter the JSON document, block a full pipe, or leak
    # owned descendant processes.
    $result = [Hexalith.Builds.ConsumerAuthority.ProcessRunner]::Run(
        $Executable,
        [string[]] $Arguments,
        $TimeoutSeconds * 1000,
        $DrainTimeoutSeconds * 1000,
        $MaxStdoutBytes,
        $MaxStderrBytes,
        $MaxDiagnosticChars)

    if ($result.StdoutExceeded) {
        $stdoutDiagnostic = [Hexalith.Builds.ConsumerAuthority.ProcessRunner]::FormatDiagnosticTail(
            $result.Stdout, $MaxDiagnosticChars, $true, $result.StdoutTotalBytes)
        $stderrDiagnostic = [Hexalith.Builds.ConsumerAuthority.ProcessRunner]::FormatDiagnosticTail(
            $result.Stderr, $MaxDiagnosticChars, $result.StderrTruncated, $result.StderrTotalBytes)
        throw "$Description exceeded the stdout limit of $MaxStdoutBytes bytes and its owned process tree was terminated.`nStandard output:`n$stdoutDiagnostic`nStandard error:`n$stderrDiagnostic"
    }

    if ($result.TimedOut) {
        $stdoutDiagnostic = [Hexalith.Builds.ConsumerAuthority.ProcessRunner]::FormatDiagnosticTail(
            $result.Stdout, $MaxDiagnosticChars, $result.StdoutTruncated, $result.StdoutTotalBytes)
        $stderrDiagnostic = [Hexalith.Builds.ConsumerAuthority.ProcessRunner]::FormatDiagnosticTail(
            $result.Stderr, $MaxDiagnosticChars, $result.StderrTruncated, $result.StderrTotalBytes)
        throw "$Description timed out after $TimeoutSeconds second(s) and its owned process tree was terminated.`nStandard output:`n$stdoutDiagnostic`nStandard error:`n$stderrDiagnostic"
    }

    if ($result.DrainTimedOut) {
        $stdoutDiagnostic = [Hexalith.Builds.ConsumerAuthority.ProcessRunner]::FormatDiagnosticTail(
            $result.Stdout, $MaxDiagnosticChars, $result.StdoutTruncated, $result.StdoutTotalBytes)
        $stderrDiagnostic = [Hexalith.Builds.ConsumerAuthority.ProcessRunner]::FormatDiagnosticTail(
            $result.Stderr, $MaxDiagnosticChars, $result.StderrTruncated, $result.StderrTotalBytes)
        throw "$Description exceeded the stream-drain timeout of $DrainTimeoutSeconds second(s) after process exit and its owned process tree was terminated.`nStandard output:`n$stdoutDiagnostic`nStandard error:`n$stderrDiagnostic"
    }

    if ($result.ExitCode -ne 0) {
        $stdoutDiagnostic = [Hexalith.Builds.ConsumerAuthority.ProcessRunner]::FormatDiagnosticTail(
            $result.Stdout, $MaxDiagnosticChars, $false, $result.StdoutTotalBytes)
        $stderrDiagnostic = [Hexalith.Builds.ConsumerAuthority.ProcessRunner]::FormatDiagnosticTail(
            $result.Stderr, $MaxDiagnosticChars, $result.StderrTruncated, $result.StderrTotalBytes)
        throw "$Description exited with code $($result.ExitCode).`nStandard output:`n$stdoutDiagnostic`nStandard error:`n$stderrDiagnostic"
    }

    if (-not [string]::IsNullOrEmpty($result.Stderr)) {
        if ($result.StderrTruncated) {
            [Console]::Error.Write(
                "[stderr truncated; retained last $MaxStderrBytes of $($result.StderrTotalBytes) bytes]`n$($result.Stderr)")
        }
        else {
            [Console]::Error.Write($result.Stderr)
        }
    }

    try {
        if ([string]::IsNullOrWhiteSpace($result.Stdout)) {
            throw 'The JSON document is empty.'
        }
        return ConvertFrom-Json -InputObject $result.Stdout -ErrorAction Stop
    }
    catch {
        $stdoutDiagnostic = [Hexalith.Builds.ConsumerAuthority.ProcessRunner]::FormatDiagnosticTail(
            $result.Stdout, $MaxDiagnosticChars, $false, $result.StdoutTotalBytes)
        throw "$Description returned malformed JSON. $($_.Exception.GetBaseException().Message)`nStandard output:`n$stdoutDiagnostic"
    }
}

function Invoke-ProjectEvaluation {
    param(
        [Parameter(Mandatory = $true)]
        [string] $ProjectPath,

        [Parameter(Mandatory = $true)]
        [string[]] $Arguments
    )

    return Invoke-JsonEvaluation -Executable 'dotnet' `
        -Arguments (@('msbuild', $ProjectPath, '-nologo') + $Arguments) `
        -Description "Evaluation of '$ProjectPath'"
}

try {
    $resolvedRepositoryRoot = Resolve-ExistingPath `
        -Path $RepositoryRoot -Description 'Repository root' -PathType Container
    $resolvedCatalogPath = Resolve-ExistingPath `
        -Path $CatalogPath -Description 'Authoritative catalog' -PathType Leaf
}
catch {
    [Console]::Error.WriteLine("Consumer package authority validation failed: $($_.Exception.Message)")
    exit 1
}

$failures = [System.Collections.Generic.List[string]]::new()
$catalogXml = Read-XmlFile -Path $resolvedCatalogPath
$authoritativeVersionProperties = @{}
foreach ($packageVersion in @($catalogXml.SelectNodes("//*[local-name()='PackageVersion']"))) {
    $versionText = [string] $packageVersion.GetAttribute('Version')
    if ([string]::IsNullOrWhiteSpace($versionText)) {
        $versionNode = $packageVersion.SelectSingleNode("*[local-name()='Version']")
        if ($null -ne $versionNode) {
            $versionText = [string] $versionNode.InnerText
        }
    }

    foreach ($match in [regex]::Matches($versionText, '\$\(([A-Za-z_][A-Za-z0-9_.-]*)\)')) {
        $authoritativeVersionProperties[$match.Groups[1].Value] = $true
    }
}

$consumerXmlFiles = @(Get-ConsumerXmlFiles -Root $resolvedRepositoryRoot)
# Ordinal keys keep an exclusion bound to the exact tracked spelling.
$consumerXmlFilesByRelativePath = [System.Collections.Generic.Dictionary[string, string]]::new(
    [StringComparer]::Ordinal)
foreach ($consumerXmlFile in $consumerXmlFiles) {
    $relativeConsumerPath = [IO.Path]::GetRelativePath(
        $resolvedRepositoryRoot,
        [IO.Path]::GetFullPath($consumerXmlFile)).Replace('\', '/')
    $consumerXmlFilesByRelativePath[$relativeConsumerPath] = $consumerXmlFile
}

$excludedFiles = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
foreach ($excludedEntry in @($ExcludedPath | ForEach-Object { ([string] $_).Split(';') })) {
    $normalizedEntry = $excludedEntry.Trim().Replace('\', '/')
    if ([string]::IsNullOrWhiteSpace($normalizedEntry) -or
        [IO.Path]::IsPathRooted($normalizedEntry) -or
        $normalizedEntry.IndexOfAny([char[]] '*?[]') -ge 0 -or
        @($normalizedEntry.Split('/') | Where-Object { $_ -in @('', '.', '..') }).Count -gt 0) {
        $failures.Add("Excluded path '$excludedEntry' must be an exact repository-relative file path.")
        continue
    }

    if (-not $consumerXmlFilesByRelativePath.ContainsKey($normalizedEntry)) {
        $failures.Add("Excluded path '$excludedEntry' is not a tracked consumer MSBuild file.")
        continue
    }

    [void] $excludedFiles.Add($consumerXmlFilesByRelativePath[$normalizedEntry])
}

$consumerXmlFiles = @($consumerXmlFiles | Where-Object { -not $excludedFiles.Contains($_) })
$projectFiles = @($consumerXmlFiles | Where-Object { [IO.Path]::GetExtension($_) -ieq '.csproj' })
if ($projectFiles.Count -eq 0) {
    $failures.Add("Repository '$resolvedRepositoryRoot' contains no tracked .NET project files.")
}

$wrapperPath = Join-Path $resolvedRepositoryRoot 'Directory.Packages.props'
if (-not (Test-Path -LiteralPath $wrapperPath -PathType Leaf)) {
    $failures.Add("Repository root has no Directory.Packages.props wrapper.")
}
else {
    $wrapperXml = Read-XmlFile -Path $wrapperPath
    $wrapperImports = @($wrapperXml.SelectNodes("//*[local-name()='Import']"))
    if ($wrapperImports.Count -eq 0) {
        $failures.Add("Repository wrapper '$wrapperPath' does not import the authoritative catalog.")
    }
    else {
        $wrapperDirectory = [IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($wrapperPath))
        $wrapperProperties = @{}
        foreach ($propertyNode in @($wrapperXml.SelectNodes("//*[local-name()='PropertyGroup']/*"))) {
            $wrapperProperties[$propertyNode.LocalName] = [string] $propertyNode.InnerText
        }

        $catalogImportFound = $false
        $indeterminateImportFound = $false
        $resolvedImportTargets = [System.Collections.Generic.List[string]]::new()
        foreach ($wrapperImport in $wrapperImports) {
            $expandedProject = Expand-WrapperImportExpression `
                -Expression ([string] $wrapperImport.GetAttribute('Project')) `
                -Properties $wrapperProperties -WrapperDirectory $wrapperDirectory
            if ($expandedProject -match '\$\(') {
                # Unresolvable property references stay indeterminate here; the effective
                # evaluation stage below (HexalithVersionsLoaded marker and effective
                # PackageVersion comparison) is the backstop for such wrappers.
                $indeterminateImportFound = $true
                continue
            }

            $normalizedProject = $expandedProject.Replace('/', [IO.Path]::DirectorySeparatorChar)
            $normalizedProject = $normalizedProject.Replace('\', [IO.Path]::DirectorySeparatorChar)
            try {
                $normalizedProject = [IO.Path]::GetFullPath($normalizedProject, $wrapperDirectory)
            }
            catch {
                # A path .NET cannot normalize can never equal the resolved catalog path;
                # keep the expanded text for the diagnostic below.
            }

            $resolvedImportTargets.Add($normalizedProject)
            if ([StringComparer]::OrdinalIgnoreCase.Equals($normalizedProject, $resolvedCatalogPath)) {
                $catalogImportFound = $true
                break
            }
        }

        if (-not $catalogImportFound -and -not $indeterminateImportFound) {
            $failures.Add(
                "Repository wrapper '$wrapperPath' does not import the authoritative catalog '$resolvedCatalogPath'; imports resolve to: $([string]::Join(', ', $resolvedImportTargets))."
            )
        }
    }
}

foreach ($xmlPath in $consumerXmlFiles) {
    $resolvedXmlPath = [IO.Path]::GetFullPath($xmlPath)
    if ([StringComparer]::OrdinalIgnoreCase.Equals($resolvedXmlPath, $resolvedCatalogPath)) {
        continue
    }

    $relativePath = [IO.Path]::GetRelativePath($resolvedRepositoryRoot, $resolvedXmlPath)
    $xml = Read-XmlFile -Path $resolvedXmlPath
    foreach ($packageVersion in @($xml.SelectNodes("//*[local-name()='PackageVersion']"))) {
        $include = [string] $packageVersion.GetAttribute('Include')
        $update = [string] $packageVersion.GetAttribute('Update')
        if (-not [string]::IsNullOrWhiteSpace($include)) {
            $failures.Add("$relativePath contains consumer PackageVersion Include '$include'.")
        }
        elseif (-not [string]::IsNullOrWhiteSpace($update)) {
            $failures.Add("$relativePath contains consumer PackageVersion Update '$update'.")
        }
        elseif ($packageVersion.ParentNode.LocalName -eq 'ItemGroup') {
            $failures.Add("$relativePath contains a consumer PackageVersion declaration.")
        }
    }

    foreach ($itemName in @('PackageReference', 'GlobalPackageReference')) {
        foreach ($item in @($xml.SelectNodes("//*[local-name()='$itemName']"))) {
            foreach ($metadataName in @('Version', 'VersionOverride')) {
                if ($item.HasAttribute($metadataName)) {
                    $metadataValue = [string] $item.GetAttribute($metadataName)
                    $failures.Add(
                        "$relativePath contains $itemName $metadataName metadata '$metadataValue'."
                    )
                }

                foreach ($metadataNode in @($item.SelectNodes("*[local-name()='$metadataName']"))) {
                    $failures.Add(
                        "$relativePath contains $itemName nested $metadataName metadata '$($metadataNode.InnerText)'."
                    )
                }
            }
        }
    }

    foreach ($cpmProperty in @($xml.SelectNodes("//*[local-name()='ManagePackageVersionsCentrally']"))) {
        if ([string] $cpmProperty.InnerText -match '^\s*false\s*$') {
            $failures.Add("$relativePath sets ManagePackageVersionsCentrally=false.")
        }
    }

    foreach ($overrideProperty in @($xml.SelectNodes("//*[local-name()='CentralPackageVersionOverrideEnabled']"))) {
        if ([string] $overrideProperty.InnerText -notmatch '^\s*false\s*$') {
            $failures.Add("$relativePath enables CentralPackageVersionOverrideEnabled.")
        }
    }

    foreach ($propertyName in $authoritativeVersionProperties.Keys) {
        foreach ($propertyNode in @($xml.SelectNodes("//*[local-name()='$propertyName']"))) {
            $failures.Add("$relativePath overrides authoritative version property '$propertyName'.")
        }
    }
}

if ($failures.Count -gt 0) {
    Stop-Validation -Failures $failures
}

foreach ($projectPath in $projectFiles) {
    $relativeProjectPath = [IO.Path]::GetRelativePath($resolvedRepositoryRoot, $projectPath)
    $normalizedProjectPath = $relativeProjectPath.Replace('\', '/')
    if ($normalizedProjectPath -in @(
            'src/libraries/Hexalith.Builds.Module.Cli/pack/projects/EventStore/Host.csproj',
            'src/libraries/Hexalith.Builds.Module.Cli/pack/projects/Ui/Host.csproj'
        )) {
        # These packaged host shims build outside the repository with no NuGet
        # dependencies. They deliberately disable imports from the consumer tree.
        $shimXml = Read-XmlFile -Path $projectPath
        $packageItems = @($shimXml.SelectNodes("//*[local-name()='PackageReference' or local-name()='GlobalPackageReference' or local-name()='PackageVersion']"))
        $disableImport = @($shimXml.SelectNodes("//*[local-name()='ImportDirectoryPackagesProps']") |
                Where-Object { [string] $_.InnerText -match '^\s*false\s*$' })
        if ($packageItems.Count -ne 0 -or $disableImport.Count -ne 1) {
            $failures.Add("$relativeProjectPath must remain a package-free packaged host shim with ImportDirectoryPackagesProps=false.")
        }

        continue
    }

    try {
        $evaluation = Invoke-ProjectEvaluation -ProjectPath $projectPath -Arguments @(
            '-getProperty:ManagePackageVersionsCentrally'
            '-getProperty:CentralPackageVersionOverrideEnabled'
            '-getProperty:HexalithVersionsLoaded'
            '-getProperty:MSBuildProjectName'
            '-getItem:PackageReference'
            '-getItem:PackageVersion'
        )
    }
    catch {
        $failures.Add($_.Exception.Message)
        continue
    }

    if ([string] $evaluation.Properties.ManagePackageVersionsCentrally -cne 'true') {
        $failures.Add("$relativeProjectPath does not evaluate ManagePackageVersionsCentrally=true.")
    }

    if ([string] $evaluation.Properties.CentralPackageVersionOverrideEnabled -cne 'false') {
        $failures.Add("$relativeProjectPath does not evaluate CentralPackageVersionOverrideEnabled=false.")
    }

    if ([string] $evaluation.Properties.HexalithVersionsLoaded -cne 'true') {
        $failures.Add("$relativeProjectPath does not import the authoritative catalog marker.")
    }

    try {
        $catalogEvaluation = Invoke-JsonEvaluation `
            -Executable (Join-Path $PSHOME $(if ($IsWindows) { 'pwsh.exe' } else { 'pwsh' })) `
            -Arguments @('-NoLogo', '-NoProfile', '-File', (Join-Path $PSScriptRoot 'validate-central-package-versions.ps1'),
                '-CatalogPath', $resolvedCatalogPath, '-ConsumerProjectName', ([string] $evaluation.Properties.MSBuildProjectName),
                '-EmitEvaluation') `
            -Description "Authoritative catalog evaluation for '$relativeProjectPath'"
        $authoritativePackages = @{}
        foreach ($packageVersion in @($catalogEvaluation.Items.PackageVersion)) {
            $authoritativePackages[[string] $packageVersion.Identity] = [string] $packageVersion.Version
        }
    }
    catch {
        $failures.Add($_.Exception.Message)
        continue
    }

    $effectivePackages = @{}
    foreach ($packageVersion in @($evaluation.Items.PackageVersion)) {
        $identity = [string] $packageVersion.Identity
        if ([string]::IsNullOrWhiteSpace($identity) -or $effectivePackages.ContainsKey($identity)) {
            $failures.Add("$relativeProjectPath evaluates a blank or duplicate PackageVersion identity '$identity'.")
            continue
        }

        $effectivePackages[$identity] = [string] $packageVersion.Version
    }

    foreach ($authoritativePackage in $authoritativePackages.GetEnumerator()) {
        if (-not $effectivePackages.ContainsKey($authoritativePackage.Key)) {
            $failures.Add(
                "$relativeProjectPath is missing authoritative PackageVersion '$($authoritativePackage.Key)'."
            )
            continue
        }

        if ([string] $effectivePackages[$authoritativePackage.Key] -cne [string] $authoritativePackage.Value) {
            $failures.Add(
                "$relativeProjectPath resolves '$($authoritativePackage.Key)' to '$($effectivePackages[$authoritativePackage.Key])' instead of '$($authoritativePackage.Value)'."
            )
        }
    }

    foreach ($effectivePackage in $effectivePackages.GetEnumerator()) {
        if (-not $authoritativePackages.ContainsKey($effectivePackage.Key)) {
            $failures.Add(
                "$relativeProjectPath evaluates non-authoritative PackageVersion '$($effectivePackage.Key)'."
            )
        }
    }

    foreach ($packageReference in @($evaluation.Items.PackageReference)) {
        $isImplicitlyDefined = if (
            $null -ne $packageReference -and
            $packageReference.PSObject.Properties.Name -contains 'IsImplicitlyDefined'
        ) {
            [string] $packageReference.IsImplicitlyDefined
        }
        else {
            ''
        }

        if ($isImplicitlyDefined -ieq 'true') {
            continue
        }

        $identity = [string] $packageReference.Identity
        if (-not [string]::IsNullOrWhiteSpace($identity) -and -not $authoritativePackages.ContainsKey($identity)) {
            $failures.Add(
                "$relativeProjectPath PackageReference '$identity' has no authoritative catalog row."
            )
        }
    }
}

if ($failures.Count -gt 0) {
    Stop-Validation -Failures $failures
}

$excludedSummary = if ($excludedFiles.Count -gt 0) {
    " Excluded standalone probe files: $($excludedFiles.Count)."
}
else {
    ''
}

[Console]::Out.WriteLine(
    "Consumer package authority validation passed for $($projectFiles.Count) projects in '$resolvedRepositoryRoot'.$excludedSummary"
)
exit 0
