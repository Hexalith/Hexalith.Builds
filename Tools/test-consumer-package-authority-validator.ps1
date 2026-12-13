[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$validatorPath = Join-Path $PSScriptRoot 'validate-consumer-package-authority.ps1'
$pwshExecutable = Join-Path $PSHOME $(if ($IsWindows) { 'pwsh.exe' } else { 'pwsh' })
$temporaryRoot = Join-Path ([IO.Path]::GetTempPath()) "consumer-package-authority-$([Guid]::NewGuid().ToString('N'))"
$catalogPath = Join-Path $temporaryRoot 'shared/Directory.Packages.props'
$failures = [System.Collections.Generic.List[string]]::new()
$scenarioCount = 0

function Write-Utf8File {
    param(
        [Parameter(Mandatory = $true)]
        [string] $Path,

        [Parameter(Mandatory = $true)]
        [AllowEmptyString()]
        [string] $Content
    )

    $directory = Split-Path -Parent $Path
    New-Item -ItemType Directory -Path $directory -Force | Out-Null
    [IO.File]::WriteAllText($Path, $Content, [Text.UTF8Encoding]::new($true))
}

function New-ConsumerFixture {
    param(
        [Parameter(Mandatory = $true)]
        [string] $Name,

        [AllowEmptyString()]
        [string] $WrapperContent = '',

        [AllowEmptyString()]
        [string] $ProjectContent = '',

        [AllowEmptyString()]
        [string] $BuildPropsContent = ''
    )

    $root = Join-Path $temporaryRoot $Name
    if ([string]::IsNullOrWhiteSpace($WrapperContent)) {
        $WrapperContent = @"
<Project>
  <Import Project="$catalogPath" />
</Project>
"@
    }

    if ([string]::IsNullOrWhiteSpace($ProjectContent)) {
        $ProjectContent = @'
<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>net11.0</TargetFramework>
    <PackageVersion>1.0.0</PackageVersion>
  </PropertyGroup>
  <ItemGroup>
    <PackageReference Include="Fixture.Package" PrivateAssets="all" IncludeAssets="runtime; build" />
    <PackageReference Include="Implicit.Package" IsImplicitlyDefined="true" />
  </ItemGroup>
</Project>
'@
    }

    Write-Utf8File -Path (Join-Path $root 'Directory.Packages.props') -Content $WrapperContent
    Write-Utf8File -Path (Join-Path $root 'Fixture.csproj') -Content $ProjectContent
    if (-not [string]::IsNullOrWhiteSpace($BuildPropsContent)) {
        Write-Utf8File -Path (Join-Path $root 'Directory.Build.props') -Content $BuildPropsContent
    }

    return $root
}

function Test-Scenario {
    param(
        [Parameter(Mandatory = $true)]
        [string] $Name,

        [Parameter(Mandatory = $true)]
        [string] $RepositoryRoot,

        [Parameter(Mandatory = $true)]
        [int] $ExpectedExitCode,

        [Parameter(Mandatory = $true)]
        [string] $ExpectedOutput,

        [string[]] $ExcludedPath = @(),

        [hashtable] $EnvironmentOverrides = @{}
    )

    $script:scenarioCount++
    # Pass exclusions the way `pwsh -File` callers must: one semicolon-separated argument.
    $exclusionArguments = @(if ($ExcludedPath.Count -gt 0) { '-ExcludedPath'; [string]::Join(';', $ExcludedPath) })
    if ($EnvironmentOverrides.Count -gt 0) {
        $startInfo = [Diagnostics.ProcessStartInfo]::new($pwshExecutable)
        $startInfo.UseShellExecute = $false
        $startInfo.RedirectStandardOutput = $true
        $startInfo.RedirectStandardError = $true
        $startInfo.StandardOutputEncoding = [Text.UTF8Encoding]::new($false)
        $startInfo.StandardErrorEncoding = [Text.UTF8Encoding]::new($false)
        foreach ($arg in @('-NoLogo', '-NoProfile', '-File', $validatorPath, '-RepositoryRoot', $RepositoryRoot, '-CatalogPath', $catalogPath) + $exclusionArguments) {
            $startInfo.ArgumentList.Add([string] $arg)
        }
        foreach ($entry in $EnvironmentOverrides.GetEnumerator()) {
            $startInfo.Environment[[string] $entry.Key] = [string] $entry.Value
        }
        $process = [Diagnostics.Process]::new()
        try {
            $process.StartInfo = $startInfo
            if (-not $process.Start()) {
                throw "Failed to start validator process for '$Name'."
            }
            $stdoutTask = $process.StandardOutput.ReadToEndAsync()
            $stderrTask = $process.StandardError.ReadToEndAsync()
            if (-not $process.WaitForExit(120000)) {
                try { $process.Kill($true) } catch {}
                throw "$Name timed out after 120 seconds."
            }
            $stdoutText = $stdoutTask.GetAwaiter().GetResult()
            $stderrText = $stderrTask.GetAwaiter().GetResult()
            $exitCode = $process.ExitCode
            $outputText = [string]::Join("`n", @(@($stdoutText, $stderrText) | Where-Object { -not [string]::IsNullOrEmpty($_) }))
        }
        finally {
            $process.Dispose()
        }
    }
    else {
        $output = @(
            & $pwshExecutable -NoLogo -NoProfile -File $validatorPath `
                -RepositoryRoot $RepositoryRoot -CatalogPath $catalogPath @exclusionArguments 2>&1
        )
        $exitCode = $LASTEXITCODE
        $outputText = [string]::Join("`n", @($output | ForEach-Object { [string] $_ }))
    }
    if ($exitCode -ne $ExpectedExitCode) {
        $script:failures.Add(
            "$Name expected exit code $ExpectedExitCode but received $exitCode. Output: $outputText"
        )
        return
    }

    if ($outputText -notlike "*$ExpectedOutput*") {
        $script:failures.Add("$Name output did not contain '$ExpectedOutput'. Output: $outputText")
    }
}

function Test-ProcessTerminated {
    param(
        [Parameter(Mandatory = $true)]
        [int] $ProcessId,

        [int] $WaitMilliseconds = 2000
    )

    $deadline = [Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        $alive = $false
        try {
            $process = [Diagnostics.Process]::GetProcessById($ProcessId)
            try {
                $alive = -not $process.HasExited
            }
            finally {
                $process.Dispose()
            }
        }
        catch {
            $alive = $false
        }

        if (-not $alive) {
            return $true
        }

        if ($deadline.ElapsedMilliseconds -ge $WaitMilliseconds) {
            return $false
        }

        Start-Sleep -Milliseconds 50
    }
}

function Stop-ProcessIfAlive {
    param(
        [int] $ProcessId
    )

    if ($ProcessId -le 0) {
        return
    }

    try {
        $process = [Diagnostics.Process]::GetProcessById($ProcessId)
        try {
            if (-not $process.HasExited) {
                $process.Kill($true)
            }
        }
        finally {
            $process.Dispose()
        }
    }
    catch {
    }
}

New-Item -ItemType Directory -Path $temporaryRoot -Force | Out-Null
try {
    # Exercise the real native-process reader without loading the validator's executable
    # entry point. The child processes keep stdout and stderr physically independent.
    $validatorAst = [Management.Automation.Language.Parser]::ParseFile($validatorPath, [ref] $null, [ref] $null)
    $jsonEvaluationFunction = $validatorAst.Find({
            param($node)
            $node -is [Management.Automation.Language.FunctionDefinitionAst] -and
            $node.Name -eq 'Invoke-JsonEvaluation'
        }, $true)
    . ([scriptblock]::Create($jsonEvaluationFunction.Extent.Text))

    $script:scenarioCount++
    $noticePath = Join-Path $temporaryRoot 'evaluation-with-notice.ps1'
    Write-Utf8File -Path $noticePath -Content @'
[Console]::Error.WriteLine('MSBuild server started on stderr.')
[Console]::Out.WriteLine('{"Properties":{"MSBuildProjectName":"Fixture"}}')
exit 0
'@
    $stderrWriter = [IO.StringWriter]::new()
    $originalErrorWriter = [Console]::Error
    try {
        [Console]::SetError($stderrWriter)
        $noticeEvaluation = Invoke-JsonEvaluation -Executable $pwshExecutable `
            -Arguments @('-NoLogo', '-NoProfile', '-File', $noticePath) -Description 'Notice fixture'
        $noticeStderr = $stderrWriter.ToString()
        if ($noticeEvaluation.Properties.MSBuildProjectName -cne 'Fixture' -or
            $noticeStderr -notlike '*MSBuild server started on stderr.*' -or
            $noticeStderr -like '*truncated*') {
            $failures.Add('Successful evaluation must parse stdout JSON and retain its stderr notice separately.')
        }
    }
    finally {
        [Console]::SetError($originalErrorWriter)
        $stderrWriter.Dispose()
    }

    $script:scenarioCount++
    $failingPath = Join-Path $temporaryRoot 'evaluation-failure.ps1'
    Write-Utf8File -Path $failingPath -Content @'
[Console]::Out.WriteLine('stdout evaluation diagnostic')
[Console]::Error.WriteLine('stderr evaluation diagnostic')
exit 23
'@
    try {
        $null = Invoke-JsonEvaluation -Executable $pwshExecutable `
            -Arguments @('-NoLogo', '-NoProfile', '-File', $failingPath) -Description 'Failing fixture'
        $failures.Add('Nonzero evaluation must fail before attempting to parse its output.')
    }
    catch {
        $diagnostic = $_.Exception.Message
        foreach ($expected in @('exited with code 23', 'stdout evaluation diagnostic', 'stderr evaluation diagnostic')) {
            if ($diagnostic -notlike "*$expected*") {
                $failures.Add("Nonzero evaluation lost '$expected'. Output: $diagnostic")
            }
        }
    }

    $script:scenarioCount++
    $malformedPath = Join-Path $temporaryRoot 'evaluation-malformed.ps1'
    Write-Utf8File -Path $malformedPath -Content @'
[Console]::Out.WriteLine('MSBuild notice on stdout is not JSON.')
[Console]::Out.WriteLine('{"Properties":{"MSBuildProjectName":"Fixture"}}')
exit 0
'@
    try {
        $null = Invoke-JsonEvaluation -Executable $pwshExecutable `
            -Arguments @('-NoLogo', '-NoProfile', '-File', $malformedPath) -Description 'Malformed fixture'
        $failures.Add('Successful exit with polluted stdout must remain a malformed-JSON failure.')
    }
    catch {
        if ($_.Exception.Message -notlike '*returned malformed JSON*') {
            $failures.Add("Malformed evaluation lost its JSON failure diagnostic: $($_.Exception.Message)")
        }
    }

    $script:scenarioCount++
    $hungDescendantScript = Join-Path $temporaryRoot 'evaluation-hung-descendant.ps1'
    Write-Utf8File -Path $hungDescendantScript -Content @'
param([string] $PidFile)
$tempPidFile = "$PidFile.tmp.$PID"
[IO.File]::WriteAllText($tempPidFile, [string] $PID)
[IO.File]::Move($tempPidFile, $PidFile, $true)
Start-Sleep -Seconds 60
'@
    $hungTreePath = Join-Path $temporaryRoot 'evaluation-hung-tree.ps1'
    Write-Utf8File -Path $hungTreePath -Content @'
param(
    [string] $PwshPath,
    [string] $DescendantScript,
    [string] $ParentPidFile,
    [string] $ChildPidFile
)
$tempParentPidFile = "$ParentPidFile.tmp.$PID"
[IO.File]::WriteAllText($tempParentPidFile, [string] $PID)
[IO.File]::Move($tempParentPidFile, $ParentPidFile, $true)
$startInfo = [Diagnostics.ProcessStartInfo]::new($PwshPath)
$startInfo.UseShellExecute = $false
$startInfo.ArgumentList.Add('-NoLogo')
$startInfo.ArgumentList.Add('-NoProfile')
$startInfo.ArgumentList.Add('-File')
$startInfo.ArgumentList.Add($DescendantScript)
$startInfo.ArgumentList.Add($ChildPidFile)
$child = [Diagnostics.Process]::Start($startInfo)
$readyWait = [Diagnostics.Stopwatch]::StartNew()
while (-not (Test-Path -LiteralPath $ChildPidFile) -and $readyWait.ElapsedMilliseconds -lt 10000) {
    Start-Sleep -Milliseconds 25
}
[Console]::Out.WriteLine('partial stdout before hang')
[Console]::Error.WriteLine('partial stderr before hang')
Start-Sleep -Seconds 60
'@
    $hungParentPidFile = Join-Path $temporaryRoot 'hung-parent.pid'
    $hungChildPidFile = Join-Path $temporaryRoot 'hung-child.pid'
    $hungParentPid = 0
    $hungChildPid = 0
    $hungStopwatch = [Diagnostics.Stopwatch]::StartNew()
    try {
        try {
            $null = Invoke-JsonEvaluation -Executable $pwshExecutable `
                -Arguments @('-NoLogo', '-NoProfile', '-File', $hungTreePath, $pwshExecutable, $hungDescendantScript, $hungParentPidFile, $hungChildPidFile) `
                -Description 'Hung tree fixture' -TimeoutSeconds 8 -DrainTimeoutSeconds 2 -MaxDiagnosticChars 2048
            $failures.Add('Hung evaluator exceeding timeout must throw.')
        }
        catch {
            $diagnostic = $_.Exception.Message
            if ($hungStopwatch.Elapsed.TotalSeconds -ge 25) {
                $failures.Add("Hung evaluator did not abort within its deadline (elapsed $($hungStopwatch.Elapsed.TotalSeconds)s).")
            }

            foreach ($expected in @('Hung tree fixture', 'timed out', '8 second')) {
                if ($diagnostic -notlike "*$expected*") {
                    $failures.Add("Hung evaluator error lost '$expected'. Output: $diagnostic")
                }
            }

            if ($diagnostic.Length -gt 5000) {
                $failures.Add("Hung evaluator error message was not bounded (length $($diagnostic.Length)).")
            }
        }

        if (Test-Path -LiteralPath $hungParentPidFile) {
            $hungParentPid = [int] (Get-Content -LiteralPath $hungParentPidFile -Raw).Trim()
        }
        if (Test-Path -LiteralPath $hungChildPidFile) {
            $hungChildPid = [int] (Get-Content -LiteralPath $hungChildPidFile -Raw).Trim()
        }

        if ($hungParentPid -le 0 -or $hungChildPid -le 0) {
            $failures.Add("Hung evaluator fixture did not record both parent ($hungParentPid) and descendant ($hungChildPid) PIDs.")
        }
        else {
            if (-not (Test-ProcessTerminated -ProcessId $hungParentPid)) {
                $failures.Add("Hung evaluator direct child PID $hungParentPid survived timeout cleanup.")
            }
            if (-not (Test-ProcessTerminated -ProcessId $hungChildPid)) {
                $failures.Add("Hung evaluator spawned descendant PID $hungChildPid survived timeout cleanup.")
            }
        }
    }
    finally {
        Stop-ProcessIfAlive -ProcessId $hungChildPid
        Stop-ProcessIfAlive -ProcessId $hungParentPid
    }

    $script:scenarioCount++
    $drainTimeoutPath = Join-Path $temporaryRoot 'evaluation-drain-timeout.ps1'
    Write-Utf8File -Path $drainTimeoutPath -Content @'
param(
    [string] $PwshPath,
    [string] $DescendantScript,
    [string] $ParentPidFile,
    [string] $ChildPidFile
)
$tempParentPidFile = "$ParentPidFile.tmp.$PID"
[IO.File]::WriteAllText($tempParentPidFile, [string] $PID)
[IO.File]::Move($tempParentPidFile, $ParentPidFile, $true)
$startInfo = [Diagnostics.ProcessStartInfo]::new($PwshPath)
$startInfo.UseShellExecute = $false
$startInfo.ArgumentList.Add('-NoLogo')
$startInfo.ArgumentList.Add('-NoProfile')
$startInfo.ArgumentList.Add('-File')
$startInfo.ArgumentList.Add($DescendantScript)
$startInfo.ArgumentList.Add($ChildPidFile)
$child = [Diagnostics.Process]::Start($startInfo)
$readyWait = [Diagnostics.Stopwatch]::StartNew()
while (-not (Test-Path -LiteralPath $ChildPidFile) -and $readyWait.ElapsedMilliseconds -lt 10000) {
    Start-Sleep -Milliseconds 25
}
[Console]::Out.WriteLine('{"Properties":{"MSBuildProjectName":"Fixture"}}')
[Console]::Out.Flush()
exit 0
'@
    $drainParentPidFile = Join-Path $temporaryRoot 'drain-parent.pid'
    $drainChildPidFile = Join-Path $temporaryRoot 'drain-child.pid'
    $drainParentPid = 0
    $drainChildPid = 0
    $drainStopwatch = [Diagnostics.Stopwatch]::StartNew()
    try {
        try {
            $null = Invoke-JsonEvaluation -Executable $pwshExecutable `
                -Arguments @('-NoLogo', '-NoProfile', '-File', $drainTimeoutPath, $pwshExecutable, $hungDescendantScript, $drainParentPidFile, $drainChildPidFile) `
                -Description 'Drain timeout fixture' -TimeoutSeconds 15 -DrainTimeoutSeconds 2 -MaxDiagnosticChars 2048
            $failures.Add('Evaluator with a leaked descendant holding streams open must fail on stream-drain timeout.')
        }
        catch {
            $diagnostic = $_.Exception.Message
            if ($drainStopwatch.Elapsed.TotalSeconds -gt 12) {
                $failures.Add("Stream-drain timeout did not abort promptly (elapsed $($drainStopwatch.Elapsed.TotalSeconds)s).")
            }

            foreach ($expected in @('Drain timeout fixture', 'stream-drain timeout', '2 second')) {
                if ($diagnostic -notlike "*$expected*") {
                    $failures.Add("Stream-drain timeout error lost '$expected'. Output: $diagnostic")
                }
            }

            if ($diagnostic.Length -gt 5000) {
                $failures.Add("Stream-drain timeout error message was not bounded (length $($diagnostic.Length)).")
            }
        }

        if (Test-Path -LiteralPath $drainParentPidFile) {
            $drainParentPid = [int] (Get-Content -LiteralPath $drainParentPidFile -Raw).Trim()
        }
        if (Test-Path -LiteralPath $drainChildPidFile) {
            $drainChildPid = [int] (Get-Content -LiteralPath $drainChildPidFile -Raw).Trim()
        }

        if ($drainParentPid -le 0 -or $drainChildPid -le 0) {
            $failures.Add("Stream-drain fixture did not record both parent ($drainParentPid) and descendant ($drainChildPid) PIDs.")
        }
        else {
            if (-not (Test-ProcessTerminated -ProcessId $drainChildPid)) {
                $failures.Add("Reparented descendant PID $drainChildPid survived post-exit stream-drain cleanup.")
            }
        }
    }
    finally {
        Stop-ProcessIfAlive -ProcessId $drainChildPid
        Stop-ProcessIfAlive -ProcessId $drainParentPid
    }

    $script:scenarioCount++
    $noisyStdoutPath = Join-Path $temporaryRoot 'evaluation-noisy-stdout.ps1'
    Write-Utf8File -Path $noisyStdoutPath -Content @'
$chunk = 's' * 65536
for ($i = 0; $i -lt 160; $i++) {
    [Console]::Out.Write($chunk)
}
exit 0
'@
    try {
        $null = Invoke-JsonEvaluation -Executable $pwshExecutable `
            -Arguments @('-NoLogo', '-NoProfile', '-File', $noisyStdoutPath) `
            -Description 'Noisy stdout fixture' -TimeoutSeconds 15 -MaxDiagnosticChars 2048
        $failures.Add('Multi-MiB stdout exceeding limit must fail instead of returning or exhausting memory.')
    }
    catch {
        $diagnostic = $_.Exception.Message
        foreach ($expected in @('Noisy stdout fixture', 'stdout limit', '8388608')) {
            if ($diagnostic -notlike "*$expected*") {
                $failures.Add("Noisy stdout error lost '$expected'. Output: $diagnostic")
            }
        }

        if ($diagnostic.Length -gt 5000) {
            $failures.Add("Noisy stdout error message was not bounded (length $($diagnostic.Length)).")
        }
    }

    $script:scenarioCount++
    $noisyStderrFailPath = Join-Path $temporaryRoot 'evaluation-noisy-stderr-fail.ps1'
    Write-Utf8File -Path $noisyStderrFailPath -Content @'
$stdoutChunk = 'o' * 65536
[Console]::Out.Write($stdoutChunk)
[Console]::Out.Write('STDOUT-NOISY-TAIL-MARKER')
$stderrChunk = 'e' * 65536
for ($i = 0; $i -lt 48; $i++) {
    [Console]::Error.Write($stderrChunk)
}
[Console]::Error.Write('STDERR-NOISY-TAIL-MARKER')
exit 19
'@
    try {
        $null = Invoke-JsonEvaluation -Executable $pwshExecutable `
            -Arguments @('-NoLogo', '-NoProfile', '-File', $noisyStderrFailPath) `
            -Description 'Noisy stderr failure fixture' -TimeoutSeconds 15 -MaxDiagnosticChars 2048
        $failures.Add('Nonzero evaluator with multi-MiB stderr must fail with bounded diagnostics.')
    }
    catch {
        $diagnostic = $_.Exception.Message
        foreach ($expected in @('Noisy stderr failure fixture', 'exited with code 19', 'STDOUT-NOISY-TAIL-MARKER', 'STDERR-NOISY-TAIL-MARKER', 'truncated')) {
            if ($diagnostic -notlike "*$expected*") {
                $failures.Add("Noisy stderr failure error lost '$expected'. Output: $diagnostic")
            }
        }

        if ($diagnostic.Length -gt 5000) {
            $failures.Add("Noisy stderr failure error message was not bounded (length $($diagnostic.Length)).")
        }
    }

    $script:scenarioCount++
    $noisyStderrSuccessPath = Join-Path $temporaryRoot 'evaluation-noisy-stderr-success.ps1'
    Write-Utf8File -Path $noisyStderrSuccessPath -Content @'
$stderrChunk = 'w' * 65536
for ($i = 0; $i -lt 48; $i++) {
    [Console]::Error.Write($stderrChunk)
}
[Console]::Error.Write('STDERR-NOTICE-TAIL-MARKER')
[Console]::Out.WriteLine('{"Properties":{"MSBuildProjectName":"Fixture"}}')
exit 0
'@
    $noisyStderrWriter = [IO.StringWriter]::new()
    $originalNoisyErrorWriter = [Console]::Error
    try {
        [Console]::SetError($noisyStderrWriter)
        $noisyNoticeEvaluation = Invoke-JsonEvaluation -Executable $pwshExecutable `
            -Arguments @('-NoLogo', '-NoProfile', '-File', $noisyStderrSuccessPath) `
            -Description 'Noisy stderr notice fixture' -TimeoutSeconds 15
        $forwardedNoisyStderr = $noisyStderrWriter.ToString()
        if ($noisyNoticeEvaluation.Properties.MSBuildProjectName -cne 'Fixture' -or
            $forwardedNoisyStderr -notlike '*STDERR-NOTICE-TAIL-MARKER*' -or
            $forwardedNoisyStderr -notlike '*truncated*' -or
            $forwardedNoisyStderr.Length -gt 70000) {
            $failures.Add("Exit-0 evaluator with multi-MiB stderr must parse JSON and cap forwarded stderr (length $($forwardedNoisyStderr.Length)).")
        }
    }
    finally {
        [Console]::SetError($originalNoisyErrorWriter)
        $noisyStderrWriter.Dispose()
    }

    Write-Utf8File -Path $catalogPath -Content @'
<Project>
  <PropertyGroup>
    <ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally>
    <CentralPackageVersionOverrideEnabled>false</CentralPackageVersionOverrideEnabled>
    <HexalithVersionsLoaded>true</HexalithVersionsLoaded>
    <FixtureVersion>1.2.3</FixtureVersion>
    <FixtureVersion Condition="'$(MSBuildProjectName)' == 'Stable.Consumer'">1.0.0</FixtureVersion>
    <HexalithCommonsVersion Condition="'$(HexalithCommonsVersion)' == ''">2.28.2</HexalithCommonsVersion>
  </PropertyGroup>
  <ItemGroup>
    <PackageVersion Include="Fixture.Package" Version="$(FixtureVersion)" />
    <PackageVersion Include="Hexalith.Commons" Version="$(HexalithCommonsVersion)" />
  </ItemGroup>
</Project>
'@

    $validRoot = New-ConsumerFixture -Name 'valid'
    Test-Scenario -Name 'Valid version-free consumer' -RepositoryRoot $validRoot -ExpectedExitCode 0 `
        -ExpectedOutput 'consumer package authority validation passed'

    $script:scenarioCount++
    $callerPath = Join-Path $temporaryRoot 'exit-code-caller.ps1'
    Write-Utf8File -Path $callerPath -Content @'
param([string] $ValidatorPath, [string] $RepositoryRoot, [string] $CatalogPath)
Set-Location -LiteralPath $RepositoryRoot
& $ValidatorPath -RepositoryRoot $RepositoryRoot -CatalogPath $CatalogPath
exit $LASTEXITCODE
'@
    $callerOutput = @(& $pwshExecutable -NoLogo -NoProfile -File $callerPath `
            -ValidatorPath $validatorPath -RepositoryRoot $validRoot -CatalogPath $catalogPath 2>&1)
    $callerExitCode = $LASTEXITCODE
    $callerOutputText = [string]::Join("`n", @($callerOutput | ForEach-Object { [string] $_ }))
    if ($callerExitCode -ne 0 -or $callerOutputText -notlike '*consumer package authority validation passed*') {
        $failures.Add("Valid non-Git consumer must return zero through a caller exiting LASTEXITCODE; received $callerExitCode. Output: $callerOutputText")
    }

    $stableRoot = New-ConsumerFixture -Name 'central-stable-selection'
    Move-Item -LiteralPath (Join-Path $stableRoot 'Fixture.csproj') -Destination (Join-Path $stableRoot 'Stable.Consumer.csproj')
    Test-Scenario -Name 'Project-specific central stable selection' -RepositoryRoot $stableRoot -ExpectedExitCode 0 `
        -ExpectedOutput 'consumer package authority validation passed'

    $centralPropertyOverride = New-ConsumerFixture -Name 'central-selection-property-override' -BuildPropsContent @'
<Project><PropertyGroup><FixtureVersion>9.9.9</FixtureVersion></PropertyGroup></Project>
'@
    Test-Scenario -Name 'Consumer selection-property override' -RepositoryRoot $centralPropertyOverride -ExpectedExitCode 1 `
        -ExpectedOutput "overrides authoritative version property 'FixtureVersion'"

    foreach ($drift in @(
        @{ Name = 'duplicate'; Item = '<PackageVersion Include="Fixture.Package" Version="1.2.3" />'; Diagnostic = 'duplicate PackageVersion identity' }
        @{ Name = 'missing'; Item = '<PackageVersion Remove="Fixture.Package" />'; Diagnostic = 'is missing authoritative PackageVersion' }
        @{ Name = 'version'; Item = '<PackageVersion Update="Fixture.Package" Version="9.9.9" />'; Diagnostic = "instead of '1.2.3'" }
        @{ Name = 'unresolved'; Item = '<PackageVersion Update="Fixture.Package" Version="$(UndefinedVersion)" />'; Diagnostic = "instead of '1.2.3'" }
    )) {
        # Import an outside file so static consumer scanning cannot be the only backstop.
        $outsidePath = Join-Path $temporaryRoot "outside-$($drift.Name).props"
        Write-Utf8File -Path $outsidePath -Content "<Project><ItemGroup>$($drift.Item)</ItemGroup></Project>"
        $driftRoot = New-ConsumerFixture -Name "effective-$($drift.Name)"
        Write-Utf8File -Path (Join-Path $driftRoot 'Directory.Build.targets') -Content "<Project><Import Project=""$outsidePath"" /></Project>"
        Test-Scenario -Name "Effective imported $($drift.Name)" -RepositoryRoot $driftRoot -ExpectedExitCode 1 `
            -ExpectedOutput $drift.Diagnostic
    }

    # Place a poisoned Directory.Build.rsp above both the consumer fixture and the
    # child validator's temp directory so only `-noAutoResponse` keeps the central
    # catalog probe isolated at 1.2.3 while the consumer evaluates to 9.9.9.
    $rspParent = Join-Path $temporaryRoot 'auto-response-poisoned'
    $rspTempDir = Join-Path $rspParent 'temp'
    try {
        New-Item -ItemType Directory -Path $rspTempDir -Force | Out-Null
        [IO.File]::WriteAllText((Join-Path $rspParent 'Directory.Build.rsp'), "-p:FixtureVersion=9.9.9`n", [Text.UTF8Encoding]::new($false))
        $rspConsumerRoot = New-ConsumerFixture -Name 'auto-response-poisoned/consumer'
        Test-Scenario -Name 'Poisoned ancestor Directory.Build.rsp stays isolated from central baseline' `
            -RepositoryRoot $rspConsumerRoot -ExpectedExitCode 1 `
            -ExpectedOutput "Fixture.csproj resolves 'Fixture.Package' to '9.9.9' instead of '1.2.3'." `
            -EnvironmentOverrides @{
                TMPDIR = $rspTempDir
                TEMP   = $rspTempDir
                TMP    = $rspTempDir
            }
    }
    finally {
        Remove-Item -LiteralPath $rspParent -Recurse -Force -ErrorAction SilentlyContinue
    }

    $includeRoot = New-ConsumerFixture -Name 'package-version-include' -BuildPropsContent @'
<Project><ItemGroup><PackageVersion Include="Local.Package" Version="1.0.0" /></ItemGroup></Project>
'@
    Test-Scenario -Name 'PackageVersion Include' -RepositoryRoot $includeRoot -ExpectedExitCode 1 `
        -ExpectedOutput 'consumer PackageVersion Include'

    $updateRoot = New-ConsumerFixture -Name 'package-version-update' -BuildPropsContent @'
<Project><ItemGroup><PackageVersion Update="Fixture.Package" Version="2.0.0" /></ItemGroup></Project>
'@
    Test-Scenario -Name 'Imported PackageVersion Update' -RepositoryRoot $updateRoot -ExpectedExitCode 1 `
        -ExpectedOutput 'consumer PackageVersion Update'

    $attributeRoot = New-ConsumerFixture -Name 'package-reference-version' -ProjectContent @'
<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><PackageReference Include="Fixture.Package" Version="1.2.3" /></ItemGroup></Project>
'@
    Test-Scenario -Name 'PackageReference Version attribute' -RepositoryRoot $attributeRoot -ExpectedExitCode 1 `
        -ExpectedOutput 'PackageReference Version'

    $nestedRoot = New-ConsumerFixture -Name 'package-reference-nested-version' -ProjectContent @'
<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><PackageReference Include="Fixture.Package"><Version>1.2.3</Version></PackageReference></ItemGroup></Project>
'@
    Test-Scenario -Name 'PackageReference nested Version' -RepositoryRoot $nestedRoot -ExpectedExitCode 1 `
        -ExpectedOutput 'PackageReference nested Version'

    $overrideRoot = New-ConsumerFixture -Name 'version-override' -ProjectContent @'
<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><PackageReference Include="Fixture.Package" VersionOverride="2.0.0" /></ItemGroup></Project>
'@
    Test-Scenario -Name 'PackageReference VersionOverride' -RepositoryRoot $overrideRoot -ExpectedExitCode 1 `
        -ExpectedOutput 'PackageReference VersionOverride'

    $nestedOverrideRoot = New-ConsumerFixture -Name 'nested-version-override' -ProjectContent @'
<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><PackageReference Include="Fixture.Package"><VersionOverride>2.0.0</VersionOverride></PackageReference></ItemGroup></Project>
'@
    Test-Scenario -Name 'PackageReference nested VersionOverride' -RepositoryRoot $nestedOverrideRoot `
        -ExpectedExitCode 1 -ExpectedOutput 'PackageReference nested VersionOverride'

    $globalRoot = New-ConsumerFixture -Name 'global-package-reference' -BuildPropsContent @'
<Project><ItemGroup><GlobalPackageReference Include="Fixture.Package"><Version>1.2.3</Version></GlobalPackageReference></ItemGroup></Project>
'@
    Test-Scenario -Name 'GlobalPackageReference version' -RepositoryRoot $globalRoot -ExpectedExitCode 1 `
        -ExpectedOutput 'GlobalPackageReference nested Version'

    $globalAttributeRoot = New-ConsumerFixture -Name 'global-package-reference-attribute' -BuildPropsContent @'
<Project><ItemGroup><GlobalPackageReference Include="Fixture.Package" Version="1.2.3" /></ItemGroup></Project>
'@
    Test-Scenario -Name 'GlobalPackageReference Version attribute' -RepositoryRoot $globalAttributeRoot `
        -ExpectedExitCode 1 -ExpectedOutput 'GlobalPackageReference Version'

    $optOutRoot = New-ConsumerFixture -Name 'cpm-opt-out' -ProjectContent @'
<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net11.0</TargetFramework><ManagePackageVersionsCentrally>false</ManagePackageVersionsCentrally></PropertyGroup></Project>
'@
    Test-Scenario -Name 'CPM opt-out' -RepositoryRoot $optOutRoot -ExpectedExitCode 1 `
        -ExpectedOutput 'ManagePackageVersionsCentrally=false'

    $overrideOptInRoot = New-ConsumerFixture -Name 'override-opt-in' -ProjectContent @'
<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net11.0</TargetFramework><CentralPackageVersionOverrideEnabled>true</CentralPackageVersionOverrideEnabled></PropertyGroup></Project>
'@
    Test-Scenario -Name 'Override opt-in' -RepositoryRoot $overrideOptInRoot -ExpectedExitCode 1 `
        -ExpectedOutput 'enables CentralPackageVersionOverrideEnabled'

    $propertyRoot = New-ConsumerFixture -Name 'shared-version-property' -WrapperContent @"
<Project>
  <PropertyGroup><HexalithCommonsVersion>2.28.0</HexalithCommonsVersion></PropertyGroup>
  <Import Project="$catalogPath" />
</Project>
"@
    Test-Scenario -Name 'Shared dependency-version property' -RepositoryRoot $propertyRoot -ExpectedExitCode 1 `
        -ExpectedOutput "overrides authoritative version property 'HexalithCommonsVersion'"

    $missingImportRoot = New-ConsumerFixture -Name 'missing-import' -WrapperContent @'
<Project><PropertyGroup><ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally></PropertyGroup></Project>
'@
    Test-Scenario -Name 'Missing shared import' -RepositoryRoot $missingImportRoot -ExpectedExitCode 1 `
        -ExpectedOutput 'does not import the authoritative catalog'

    $wrongImportRoot = New-ConsumerFixture -Name 'wrong-import' -WrapperContent @'
<Project>
  <PropertyGroup>
    <LocalPackageProps>$(MSBuildThisFileDirectory)Local.Packages.props</LocalPackageProps>
  </PropertyGroup>
  <Import Project="$(LocalPackageProps)" />
</Project>
'@
    Test-Scenario -Name 'Resolvable non-catalog import' -RepositoryRoot $wrongImportRoot -ExpectedExitCode 1 `
        -ExpectedOutput 'imports resolve to'

    $fallbackChainRoot = New-ConsumerFixture -Name 'fallback-chain' -WrapperContent @'
<Project>
  <PropertyGroup>
    <Hexalith1BuildPackageProps>$(MSBuildThisFileDirectory)missing/Directory.Packages.props</Hexalith1BuildPackageProps>
    <Hexalith2BuildPackageProps>$(MSBuildThisFileDirectory)../shared/Directory.Packages.props</Hexalith2BuildPackageProps>
  </PropertyGroup>
  <Import Project="$(Hexalith1BuildPackageProps)" Condition="Exists('$(Hexalith1BuildPackageProps)') And '$(HexalithVersionsLoaded)' != 'true'" />
  <Import Project="$(Hexalith2BuildPackageProps)" Condition="Exists('$(Hexalith2BuildPackageProps)') And '$(HexalithVersionsLoaded)' != 'true'" />
</Project>
'@
    Test-Scenario -Name 'Fallback-chain wrapper import' -RepositoryRoot $fallbackChainRoot -ExpectedExitCode 0 `
        -ExpectedOutput 'consumer package authority validation passed'

    $missingRowRoot = New-ConsumerFixture -Name 'missing-catalog-row' -ProjectContent @'
<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup><ItemGroup><PackageReference Include="Missing.Package" /></ItemGroup></Project>
'@
    Test-Scenario -Name 'Missing catalog row' -RepositoryRoot $missingRowRoot -ExpectedExitCode 1 `
        -ExpectedOutput "PackageReference 'Missing.Package' has no authoritative catalog row"

    $shimRoot = New-ConsumerFixture -Name 'package-free-host-shim'
    $shimPath = Join-Path $shimRoot 'src/libraries/Hexalith.Builds.Module.Cli/pack/projects/EventStore/Host.csproj'
    Write-Utf8File -Path $shimPath -Content @'
<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup><TargetFramework>net11.0</TargetFramework><ImportDirectoryPackagesProps>false</ImportDirectoryPackagesProps></PropertyGroup>
</Project>
'@
    Test-Scenario -Name 'Package-free host shim' -RepositoryRoot $shimRoot -ExpectedExitCode 0 `
        -ExpectedOutput 'consumer package authority validation passed'

    Write-Utf8File -Path $shimPath -Content @'
<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup><TargetFramework>net11.0</TargetFramework><ImportDirectoryPackagesProps>false</ImportDirectoryPackagesProps></PropertyGroup>
  <ItemGroup><PackageReference Include="Fixture.Package" /></ItemGroup>
</Project>
'@
    Test-Scenario -Name 'Host shim with package dependency' -RepositoryRoot $shimRoot -ExpectedExitCode 1 `
        -ExpectedOutput 'must remain a package-free packaged host shim'

    $probeRoot = New-ConsumerFixture -Name 'standalone-probe'
    Write-Utf8File -Path (Join-Path $probeRoot 'evidence/probe/Probe.csproj') -Content @'
<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup><TargetFramework>net11.0</TargetFramework><ManagePackageVersionsCentrally>false</ManagePackageVersionsCentrally></PropertyGroup>
  <ItemGroup><PackageReference Include="Published.Package" Version="1.0.0" /></ItemGroup>
</Project>
'@
    Write-Utf8File -Path (Join-Path $probeRoot 'evidence/other/Probe.csproj') -Content @'
<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup><TargetFramework>net11.0</TargetFramework><ManagePackageVersionsCentrally>false</ManagePackageVersionsCentrally></PropertyGroup>
  <ItemGroup><PackageReference Include="Published.Package" Version="0.9.0" /></ItemGroup>
</Project>
'@
    Test-Scenario -Name 'Unexcluded standalone probe' -RepositoryRoot $probeRoot -ExpectedExitCode 1 `
        -ExpectedOutput "PackageReference Version metadata '1.0.0'"

    Test-Scenario -Name 'Partially excluded standalone probes' -RepositoryRoot $probeRoot -ExpectedExitCode 1 `
        -ExpectedOutput "PackageReference Version metadata '0.9.0'" -ExcludedPath @('evidence/probe/Probe.csproj')

    Test-Scenario -Name 'Excluded standalone probes' -RepositoryRoot $probeRoot -ExpectedExitCode 0 `
        -ExpectedOutput 'Excluded standalone probe files: 2.' `
        -ExcludedPath @('evidence/probe/Probe.csproj', 'evidence/other/Probe.csproj')

    Test-Scenario -Name 'Stale probe exclusion' -RepositoryRoot $probeRoot -ExpectedExitCode 1 `
        -ExpectedOutput "Excluded path 'evidence/missing/Probe.csproj' is not a tracked consumer MSBuild file" `
        -ExcludedPath @('evidence/probe/Probe.csproj', 'evidence/other/Probe.csproj', 'evidence/missing/Probe.csproj')

    Test-Scenario -Name 'Case-mismatched probe exclusion' -RepositoryRoot $probeRoot -ExpectedExitCode 1 `
        -ExpectedOutput 'is not a tracked consumer MSBuild file' `
        -ExcludedPath @('evidence/probe/probe.csproj', 'evidence/other/Probe.csproj')

    foreach ($inexactExclusion in @('evidence/*/Probe.csproj', 'evidence/../evidence/probe/Probe.csproj', '/evidence/probe/Probe.csproj')) {
        Test-Scenario -Name "Inexact probe exclusion '$inexactExclusion'" -RepositoryRoot $probeRoot `
            -ExpectedExitCode 1 -ExpectedOutput 'must be an exact repository-relative file path' `
            -ExcludedPath @($inexactExclusion)
    }

    # Use the real catalog and independent clean project-name evaluation for retained consumer authority.
    $catalogPath = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../Props/Directory.Packages.props'))
    $retainedProject = @'
<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup>
<ItemGroup><PackageReference Include="Hexalith.EventStore.Gateway" /><PackageReference Include="Microsoft.AspNetCore.OpenApi" /><PackageReference Include="Microsoft.OpenApi" /></ItemGroup></Project>
'@
    foreach ($name in @('Hexalith.Parties.EventStoreGateway.TestHost', 'Hexalith.Platform.EventStoreHost',
                        'Hexalith.Builds.Module.AppHost', 'Hexalith.Builds.Module.EventStoreHost', 'Hexalith.Builds.Module.UiHost')) {
        $retainedRoot = New-ConsumerFixture -Name ("retained-" + $name) -ProjectContent $retainedProject
        Move-Item -LiteralPath (Join-Path $retainedRoot 'Fixture.csproj') -Destination (Join-Path $retainedRoot ($name + '.csproj'))
        Test-Scenario -Name "Exact retained owner view $name" -RepositoryRoot $retainedRoot -ExpectedExitCode 0 `
            -ExpectedOutput 'consumer package authority validation passed'
        Write-Utf8File -Path (Join-Path $retainedRoot 'Directory.Build.props') -Content '<Project><PropertyGroup><HexalithEventStoreVersion>5.0.0</HexalithEventStoreVersion></PropertyGroup></Project>'
        Test-Scenario -Name "Retained owner cannot locally change SDK $name" -RepositoryRoot $retainedRoot -ExpectedExitCode 1 `
            -ExpectedOutput "overrides authoritative version property 'HexalithEventStoreVersion'"
        Remove-Item -LiteralPath (Join-Path $retainedRoot 'Directory.Build.props')
        Write-Utf8File -Path (Join-Path $retainedRoot 'Directory.Build.targets') -Content '<Project><ItemGroup><PackageVersion Update="Microsoft.OpenApi" Version="3.11.0" /></ItemGroup></Project>'
        Test-Scenario -Name "Retained owner cannot locally cross OpenAPI pair $name" -RepositoryRoot $retainedRoot -ExpectedExitCode 1 `
            -ExpectedOutput 'consumer PackageVersion Update'
    }
    $unknownRoot = New-ConsumerFixture -Name 'unmeasured-retained-owner' -ProjectContent $retainedProject
    Move-Item -LiteralPath (Join-Path $unknownRoot 'Fixture.csproj') -Destination (Join-Path $unknownRoot 'Hexalith.Parties.Future.csproj')
    $outsideRetained = Join-Path $temporaryRoot 'untrusted-retained-view.props'
    Write-Utf8File -Path $outsideRetained -Content '<Project><ItemGroup><PackageVersion Update="Microsoft.OpenApi" Version="2.13.0" /></ItemGroup></Project>'
    Write-Utf8File -Path (Join-Path $unknownRoot 'Directory.Build.targets') -Content "<Project><Import Project=`"$outsideRetained`" /></Project>"
    Test-Scenario -Name 'Unmeasured owner cannot claim missing retained view through an outside import' -RepositoryRoot $unknownRoot -ExpectedExitCode 1 `
        -ExpectedOutput "instead of '3.11.1'"
}
finally {
    Remove-Item -LiteralPath $temporaryRoot -Recurse -Force -ErrorAction SilentlyContinue
}

if ($failures.Count -gt 0) {
    [Console]::Error.WriteLine("Consumer package authority validator tests failed with $($failures.Count) error(s):")
    foreach ($failure in $failures) {
        [Console]::Error.WriteLine("- $failure")
    }

    exit 1
}

[Console]::Out.WriteLine("Consumer package authority validator tests passed: $scenarioCount scenarios.")
