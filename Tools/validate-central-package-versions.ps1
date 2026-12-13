[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [string] $CatalogPath = '',

    # Catalog conditions may select versions by the actual consuming project identity.
    # This is evaluated in a clean probe, without importing consumer build files.
    [string] $ConsumerProjectName = '',

    [switch] $EmitEvaluation,

    [Parameter(DontShow = $true)]
    [ValidateRange(1, 300)]
    [int] $EvaluationTimeoutSeconds = 60,

    [Parameter(DontShow = $true)]
    [string] $EvaluatorScriptPath = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$pwshExecutable = Join-Path $PSHOME $(if ($IsWindows) { 'pwsh.exe' } else { 'pwsh' })
$nugetVersionPattern = '^(0|[1-9]\d*)(?:\.(0|[1-9]\d*)){0,3}(?:-(?:0|[1-9]\d*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*))*)?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$'

function Stop-Validation {
    param(
        [Parameter(Mandatory = $true)]
        [string] $Message
    )

    [Console]::Error.WriteLine("Central package version validation failed: $Message")
    exit 1
}

function Resolve-ExistingFile {
    param(
        [Parameter(Mandatory = $true)]
        [string] $Path,

        [Parameter(Mandatory = $true)]
        [string] $Description
    )

    try {
        $resolved = Resolve-Path -LiteralPath $Path -ErrorAction Stop
    }
    catch {
        Stop-Validation "$Description was not found: $Path"
    }

    if (-not (Test-Path -LiteralPath $resolved.ProviderPath -PathType Leaf)) {
        Stop-Validation "$Description is not a file: $Path"
    }

    return $resolved.ProviderPath
}

function Read-StrictUtf8BomFile {
    param(
        [Parameter(Mandatory = $true)]
        [string] $Path
    )

    try {
        $bytes = [IO.File]::ReadAllBytes($Path)
    }
    catch {
        Stop-Validation "central catalog bytes could not be read. $($_.Exception.GetBaseException().Message)"
    }

    if (
        $bytes.Length -lt 3 -or
        $bytes[0] -ne 0xEF -or
        $bytes[1] -ne 0xBB -or
        $bytes[2] -ne 0xBF
    ) {
        Stop-Validation 'central catalog must begin with the UTF-8 BOM bytes EF BB BF.'
    }

    try {
        return [Text.UTF8Encoding]::new($false, $true).GetString($bytes, 3, $bytes.Length - 3)
    }
    catch {
        Stop-Validation "central catalog is not valid strict UTF-8. $($_.Exception.GetBaseException().Message)"
    }
}

function Invoke-CatalogEvaluation {
    param(
        [Parameter(Mandatory = $true)]
        [string] $ResolvedCatalogPath,

        [AllowEmptyString()]
        [string] $ResolvedEvaluatorScriptPath
    )

    $probeDirectory = ''
    $evaluationPath = $ResolvedCatalogPath
    if (-not [string]::IsNullOrWhiteSpace($ConsumerProjectName)) {
        if ($ConsumerProjectName -notmatch '^[A-Za-z0-9_.-]+$' -or $ConsumerProjectName -in @('.', '..')) {
            Stop-Validation 'consumer project name must be a simple MSBuild project identity.'
        }

        $probeDirectory = Join-Path ([IO.Path]::GetTempPath()) "central-catalog-$([Guid]::NewGuid().ToString('N'))"
        [void] [IO.Directory]::CreateDirectory($probeDirectory)
        $evaluationPath = Join-Path $probeDirectory "$ConsumerProjectName.proj"
        $escapedCatalog = [Security.SecurityElement]::Escape($ResolvedCatalogPath)
        [IO.File]::WriteAllText($evaluationPath, "<Project><Import Project=""$escapedCatalog"" /></Project>")
    }

    # Keep the evaluator inside this authenticated script's source closure. Readers
    # drain concurrently with fixed memory limits; diagnostics never become JSON.
    if (-not ('Hexalith.Builds.CentralCatalog.ProcessRunner' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace Hexalith.Builds.CentralCatalog
{
    /// <summary>Captures evaluator channels with bounded storage and deadlines.</summary>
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

        /// <summary>Runs one exact executable and returns exit status and separate channels.</summary>
        public static string[] Run(string executable, string[] arguments, int timeoutMilliseconds)
        {
            bool isLinux = RuntimeInformation.IsOSPlatform(OSPlatform.Linux);
            bool isWindows = RuntimeInformation.IsOSPlatform(OSPlatform.Windows);
            string setsidPath = isLinux ? FindSetsidPath() : null;
            bool useLinuxProcessGroup = setsidPath != null;

            var startInfo = new ProcessStartInfo
            {
                UseShellExecute = false,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                StandardOutputEncoding = new UTF8Encoding(false, true),
                StandardErrorEncoding = new UTF8Encoding(false, true),
                CreateNoWindow = true,
            };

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
            using (var process = new Process())
            {
                process.StartInfo = startInfo;
                if (isWindows)
                {
                    windowsJobHandle = TryCreateKillOnCloseJob();
                }

                int processId = 0;
                bool started = false;
                bool completedCleanly = false;
                CancellationTokenSource readCts = new CancellationTokenSource();
                Task<Tuple<string, bool>> stdout = null;
                Task<Tuple<string, bool>> stderr = null;

                try
                {
                    if (!process.Start())
                    {
                        throw new IOException("The evaluator did not start.");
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

                    stdout = ReadAsync(process.StandardOutput, 8 * 1024 * 1024, false, readCts.Token);
                    stderr = ReadAsync(process.StandardError, 16 * 1024, true, readCts.Token);
                    if (!process.WaitForExit(timeoutMilliseconds))
                    {
                        throw new TimeoutException("The evaluator exceeded its process deadline.");
                    }

                    if (!Task.WhenAll(stdout, stderr).Wait(5000))
                    {
                        throw new TimeoutException("The evaluator streams did not drain within 5 seconds.");
                    }

                    if (stdout.Result.Item2)
                    {
                        throw new InvalidDataException("The evaluator stdout exceeded the 8,388,608-character limit.");
                    }

                    int exitCode = process.ExitCode;
                    completedCleanly = exitCode == 0;
                    return new[] { exitCode.ToString(CultureInfo.InvariantCulture), stdout.Result.Item1, stderr.Result.Item1 };
                }
                finally
                {
                    try
                    {
                        if (started && !completedCleanly)
                        {
                            TerminateOwnedProcesses(process, processId, useLinuxProcessGroup, windowsJobHandle, 5000);
                        }
                        else if (completedCleanly && windowsJobHandle != IntPtr.Zero)
                        {
                            TryClearKillOnCloseJob(windowsJobHandle);
                        }
                    }
                    finally
                    {
                        if (stdout != null && stderr != null)
                        {
                            SettleReaders(stdout, stderr, readCts, 1000);
                        }

                        readCts.Dispose();

                        if (windowsJobHandle != IntPtr.Zero)
                        {
                            CloseHandle(windowsJobHandle);
                        }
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

            bool directProcessExitConfirmed = true;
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
                if (!process.HasExited && !process.WaitForExit(waitMilliseconds))
                {
                    directProcessExitConfirmed = false;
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
                    while (stopwatch.ElapsedMilliseconds < waitMilliseconds)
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

            if (!directProcessExitConfirmed)
            {
                throw new IOException("Evaluator process-tree exit could not be confirmed within 5 seconds.");
            }
        }

        private static void SettleReaders(
            Task<Tuple<string, bool>> stdout,
            Task<Tuple<string, bool>> stderr,
            CancellationTokenSource readCts,
            int waitMilliseconds)
        {
            Task all = Task.WhenAll(stdout, stderr);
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

        private static async Task<Tuple<string, bool>> ReadAsync(
            StreamReader reader,
            int limit,
            bool tail,
            CancellationToken cancellationToken)
        {
            var result = new StringBuilder();
            var buffer = new char[4096];
            bool truncated = false;
            try
            {
                int count;
                while ((count = await reader.ReadAsync(buffer.AsMemory(), cancellationToken).ConfigureAwait(false)) != 0)
                {
                    if (tail)
                    {
                        result.Append(buffer, 0, count);
                        if (result.Length > limit)
                        {
                            result.Remove(0, result.Length - limit);
                            truncated = true;
                        }
                    }
                    else
                    {
                        int retained = Math.Min(count, limit - result.Length);
                        result.Append(buffer, 0, retained);
                        truncated |= retained != count;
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

            return Tuple.Create(result.ToString(), truncated);
        }
    }
}
'@
    }
    try {
        if ([string]::IsNullOrWhiteSpace($ResolvedEvaluatorScriptPath)) {
            $executable = 'dotnet'
            $arguments = @('msbuild', $evaluationPath, '-nologo', '-noAutoResponse', '-getItem:PackageVersion')
        }
        else {
            $executable = $pwshExecutable
            $arguments = @('-NoLogo', '-NoProfile', '-File', $ResolvedEvaluatorScriptPath, $ResolvedCatalogPath)
        }

        $captured = [Hexalith.Builds.CentralCatalog.ProcessRunner]::Run(
            $executable, [string[]] $arguments, $EvaluationTimeoutSeconds * 1000)
        if ([int] $captured[0] -ne 0) {
            $stdoutTail = $captured[1].Substring([Math]::Max(0, $captured[1].Length - 16384))
            Stop-Validation "catalog evaluation exited with code $($captured[0]). stdout tail:`n$stdoutTail`nstderr tail:`n$($captured[2])"
        }

        return $captured[1]
    }
    catch {
        Stop-Validation "catalog evaluation could not complete. $($_.Exception.GetBaseException().Message)"
    }
    finally {
        if (-not [string]::IsNullOrWhiteSpace($probeDirectory)) {
            [IO.Directory]::Delete($probeDirectory, $true)
        }
    }
}

if ([string]::IsNullOrWhiteSpace($CatalogPath)) {
    $CatalogPath = Join-Path $PSScriptRoot '../Props/Directory.Packages.props'
}

$resolvedCatalogPath = Resolve-ExistingFile -Path $CatalogPath -Description 'Central package catalog'
$resolvedEvaluatorScriptPath = ''
if (-not [string]::IsNullOrWhiteSpace($EvaluatorScriptPath)) {
    $resolvedEvaluatorScriptPath = Resolve-ExistingFile -Path $EvaluatorScriptPath -Description 'Evaluator script'
}

try {
    [xml] $catalogXml = Read-StrictUtf8BomFile -Path $resolvedCatalogPath
}
catch {
    Stop-Validation "central catalog source is malformed XML. $($_.Exception.GetBaseException().Message)"
}

$sourcePackageVersions = @($catalogXml.SelectNodes("//*[local-name()='PackageVersion']"))
if ($sourcePackageVersions.Count -eq 0) {
    Stop-Validation 'central catalog source contains no PackageVersion entries.'
}

$sourceByIdentity = @{}
$namedConsumers = @($catalogXml.DocumentElement.SelectNodes("./*[local-name()='ItemGroup']/*[local-name()='HexalithCatalogConsumer']") | ForEach-Object { $_.GetAttribute('Include') })
foreach ($sourcePackageVersion in $sourcePackageVersions) {
    $sourceIdentity = [string] $sourcePackageVersion.GetAttribute('Include')
    if ([string]::IsNullOrWhiteSpace($sourceIdentity)) {
        Stop-Validation 'A source PackageVersion entry must have a nonblank Include identity.'
    }

    $sourceIdentity = $sourceIdentity.Trim()
    if ($sourceByIdentity.ContainsKey($sourceIdentity)) {
        Stop-Validation "source contains duplicate package identity '$sourceIdentity' (case-insensitive)."
    }

    $sourceVersion = [string] $sourcePackageVersion.GetAttribute('Version')
    if ([string]::IsNullOrWhiteSpace($sourceVersion)) {
        $sourceVersionNode = $sourcePackageVersion.SelectSingleNode("*[local-name()='Version']")
        if ($null -ne $sourceVersionNode) {
            $sourceVersion = [string] $sourceVersionNode.InnerText
        }
    }

    $consumer = ''
    $group = $sourcePackageVersion.ParentNode
    if ($group.LocalName -ceq 'ItemGroup' -and $group.ParentNode -eq $catalogXml.DocumentElement) {
        $condition = [regex]::Match($group.GetAttribute('Condition'), '^\s*''\$\(MSBuildProjectName\)''\s*==\s*''([A-Za-z0-9_.-]+)''\s*$')
        if ($condition.Success) {
            $consumer = $condition.Groups[1].Value
            if ($consumer -notin $namedConsumers) {
                Stop-Validation "Source package '$sourceIdentity' selects undeclared catalog consumer '$consumer'."
            }
        }
    }

    $sourceByIdentity[$sourceIdentity] = @{ Version = $sourceVersion.Trim(); Consumer = $consumer }
}

$evaluationText = Invoke-CatalogEvaluation `
    -ResolvedCatalogPath $resolvedCatalogPath `
    -ResolvedEvaluatorScriptPath $resolvedEvaluatorScriptPath

try {
    $evaluation = $evaluationText | ConvertFrom-Json -ErrorAction Stop
}
catch {
    Stop-Validation "catalog evaluation returned malformed JSON. $($_.Exception.GetBaseException().Message)"
}

if (
    $null -eq $evaluation -or
    $evaluation.PSObject.Properties.Name -notcontains 'Items' -or
    $null -eq $evaluation.Items -or
    $evaluation.Items.PSObject.Properties.Name -notcontains 'PackageVersion'
) {
    Stop-Validation 'catalog evaluation did not return an Items.PackageVersion collection.'
}

$packageVersions = @($evaluation.Items.PackageVersion)
if ($packageVersions.Count -eq 0) {
    Stop-Validation 'catalog evaluation returned no PackageVersion entries.'
}

$failures = [System.Collections.Generic.List[string]]::new()
$evaluatedByIdentity = @{}
foreach ($packageVersion in $packageVersions) {
    $identity = if (
        $null -ne $packageVersion -and
        $packageVersion.PSObject.Properties.Name -contains 'Identity'
    ) {
        [string] $packageVersion.Identity
    }
    else {
        ''
    }

    $version = if (
        $null -ne $packageVersion -and
        $packageVersion.PSObject.Properties.Name -contains 'Version'
    ) {
        [string] $packageVersion.Version
    }
    else {
        ''
    }

    $identity = $identity.Trim()
    $version = $version.Trim()
    if ([string]::IsNullOrWhiteSpace($identity)) {
        $failures.Add('A PackageVersion entry has a blank package identity.')
        continue
    }

    if ($evaluatedByIdentity.ContainsKey($identity)) {
        $failures.Add("Evaluated catalog contains duplicate package identity '$identity' (case-insensitive).")
        continue
    }

    $evaluatedByIdentity[$identity] = $version

    if ([string]::IsNullOrWhiteSpace($version)) {
        $failures.Add("Package '$identity' has a blank version.")
        continue
    }

    if ($version -match '^[vV]\d') {
        $failures.Add("Package '$identity' uses tag-prefixed version '$version'; use the NuGet version without the v prefix.")
        continue
    }

    if ($version -match '[\$%@]\(') {
        $failures.Add("Package '$identity' has unresolved MSBuild expression '$version'.")
        continue
    }

    if ($version -cnotmatch $nugetVersionPattern) {
        $failures.Add("Package '$identity' has malformed NuGet/SemVer version '$version'.")
    }
}

foreach ($sourceEntry in $sourceByIdentity.GetEnumerator()) {
    $present = $evaluatedByIdentity.ContainsKey($sourceEntry.Key)
    $consumer = $sourceEntry.Value.Consumer
    if ($consumer -and $consumer -ne $ConsumerProjectName) {
        if ($present) {
            $failures.Add("Source package '$($sourceEntry.Key)' evaluated outside its named consumer '$consumer'.")
        }
        continue
    }

    if (-not $present) {
        $failures.Add("Source package '$($sourceEntry.Key)' is missing from the evaluated catalog.")
        continue
    }

    $sourceVersion = [string] $sourceEntry.Value.Version
    $evaluatedVersion = [string] $evaluatedByIdentity[$sourceEntry.Key]
    if (
        -not [string]::IsNullOrWhiteSpace($sourceVersion) -and
        $sourceVersion -notmatch '[\$%@]\(' -and
        $sourceVersion -cne $evaluatedVersion
    ) {
        $failures.Add(
            "Package '$($sourceEntry.Key)' source version '$sourceVersion' evaluates to '$evaluatedVersion'."
        )
    }
}

foreach ($evaluatedEntry in $evaluatedByIdentity.GetEnumerator()) {
    if (-not $sourceByIdentity.ContainsKey($evaluatedEntry.Key)) {
        $failures.Add("Evaluated package '$($evaluatedEntry.Key)' has no authoritative source declaration.")
    }
}

if ($failures.Count -gt 0) {
    [Console]::Error.WriteLine("Central package version validation failed with $($failures.Count) error(s):")
    foreach ($failure in $failures) {
        [Console]::Error.WriteLine("- $failure")
    }

    exit 1
}

if ($EmitEvaluation) {
    [Console]::Out.WriteLine($evaluationText)
    exit 0
}

[Console]::Out.WriteLine(
    "Central package version validation passed for $($packageVersions.Count) entries in '$resolvedCatalogPath'."
)
