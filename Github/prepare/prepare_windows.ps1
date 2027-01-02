[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidateSet('Validate', 'Dependencies', 'Build')]
    [string]$Phase
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

function Invoke-Checked {
    param([string]$Executable, [string[]]$Arguments, [switch]$Capture)
    if ($Capture) {
        $result = & $Executable @Arguments
    }
    else {
        & $Executable @Arguments
    }
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
    if ($Capture) {
        return $result
    }
}

function Format-SafeDiagnostic {
    param([string]$Value)
    return [regex]::Replace($Value, '[\x00-\x1f\x7f-\x9f\u2028\u2029]', {
        param($match)
        '\u{0:x4}' -f [int][char]$match.Value
    })
}

function Test-ReparsePoint {
    param([string]$Path)
    if ([IO.File]::Exists($Path) -or [IO.Directory]::Exists($Path)) {
        return [bool]([IO.File]::GetAttributes($Path) -band [IO.FileAttributes]::ReparsePoint)
    }
    try {
        return [bool]([IO.File]::GetAttributes($Path) -band [IO.FileAttributes]::ReparsePoint)
    }
    catch [IO.FileNotFoundException], [IO.DirectoryNotFoundException] {
        return $false
    }
}

function Resolve-OwnedPath {
    param([string]$Value, [string]$Kind)
    if ([string]::IsNullOrEmpty($Value) -or $Value.StartsWith('/') -or
        $Value.Contains('\') -or $Value.Contains('${{') -or $Value -match '^[A-Za-z]:' -or
        $Value -match '[\x00-\x1f\x7f-\x9f]') {
        throw "Unsafe $Kind path: $(Format-SafeDiagnostic $Value)"
    }
    $segments = $Value.Split('/')
    foreach ($segment in $segments) {
        if ($segment -eq '' -or $segment -eq '.' -or $segment -eq '..') {
            throw "Unsafe $Kind path: $(Format-SafeDiagnostic $Value)"
        }
    }
    $candidate = $workspace
    foreach ($part in $segments) {
        $candidate = [IO.Path]::Combine($candidate, $part)
        if (Test-ReparsePoint $candidate) {
            throw "$Kind path contains a symbolic link or junction: $(Format-SafeDiagnostic $Value)"
        }
    }
    return [IO.Path]::GetFullPath($candidate)
}

try {
    if ($env:CI_PREPARE_SOLUTION -eq 'none') {
        exit 0
    }
    if ([string]::IsNullOrEmpty($env:GITHUB_WORKSPACE) -or -not [IO.Directory]::Exists($env:GITHUB_WORKSPACE)) {
        throw 'Workspace directory does not exist'
    }
    $workspace = [IO.Path]::TrimEndingDirectorySeparator([IO.Path]::GetFullPath($env:GITHUB_WORKSPACE))
    $solution = Resolve-OwnedPath $env:CI_PREPARE_SOLUTION 'solution'
    $globalJson = Resolve-OwnedPath $env:CI_PREPARE_GLOBAL_JSON 'global-json'
    if (-not [IO.File]::Exists($solution) -or
        [IO.Path]::GetExtension($solution) -cne '.slnx') {
        throw 'Solution must be an existing .slnx file'
    }
    if (-not [IO.File]::Exists($globalJson) -or
        [IO.Path]::GetFileName($globalJson) -cne 'global.json') {
        throw 'SDK path must be an existing global.json file'
    }
    # The module SDK directory, never the possibly nested solution directory,
    # controls SDK selection and the working directory for both product commands.
    $moduleRoot = [IO.Path]::GetDirectoryName($globalJson)
    $relativeSolution = [IO.Path]::GetRelativePath($moduleRoot, $solution)
    if ($relativeSolution -eq '..' -or $relativeSolution.StartsWith("..$([IO.Path]::DirectorySeparatorChar)") -or
        [IO.Path]::IsPathRooted($relativeSolution)) {
        throw 'Solution escapes the module SDK directory'
    }
    $additionalProjects = [Collections.Generic.List[string]]::new()
    if (-not [string]::IsNullOrEmpty($env:CI_PREPARE_ADDITIONAL_TEST_PROJECTS)) {
        $seenProjects = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
        $jsonDocument = [Text.Json.JsonDocument]::Parse($env:CI_PREPARE_ADDITIONAL_TEST_PROJECTS)
        try {
            if ($jsonDocument.RootElement.ValueKind -ne [Text.Json.JsonValueKind]::Array) {
                throw 'Additional test projects must be a JSON array'
            }
            foreach ($element in $jsonDocument.RootElement.EnumerateArray()) {
                if ($element.ValueKind -ne [Text.Json.JsonValueKind]::String) {
                    throw 'Additional test projects must contain string paths'
                }
                $project = Resolve-OwnedPath $element.GetString() 'additional test project'
                if (-not [IO.File]::Exists($project) -or
                    [IO.Path]::GetExtension($project) -cne '.csproj') {
                    throw 'Additional test project must be an existing .csproj file'
                }
                $relativeProject = [IO.Path]::GetRelativePath($moduleRoot, $project)
                if ($relativeProject -eq '..' -or $relativeProject.StartsWith("..$([IO.Path]::DirectorySeparatorChar)") -or
                    [IO.Path]::IsPathRooted($relativeProject)) {
                    throw 'Additional test project escapes the module SDK directory'
                }
                if (-not $seenProjects.Add($project)) {
                    throw 'Duplicate additional test project paths'
                }
                $additionalProjects.Add($project)
            }
        }
        finally {
            $jsonDocument.Dispose()
        }
    }
    $submodules = @()
    if (-not [string]::IsNullOrEmpty($env:CI_PREPARE_SUBMODULES)) {
        $submodules = @($env:CI_PREPARE_SUBMODULES.Split("`n"))
    }
    $seenSubmodules = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($submodulePath in $submodules) {
        if (-not $seenSubmodules.Add($submodulePath)) {
            throw 'Duplicate direct submodule paths'
        }
    }
    if ($submodules.Count -gt 0) {
        $currentDirectory = [IO.Path]::TrimEndingDirectorySeparator([IO.Path]::GetFullPath($PWD.ProviderPath))
        $pushedWorkspace = $currentDirectory -cne $workspace
        if ($pushedWorkspace) {
            Push-Location -LiteralPath $workspace
        }
        try {
            # Use NUL records so quoted Git names and whitespace remain literal.
            $records = (Invoke-Checked git @('config', '-z', '--file', '.gitmodules', '--get-regexp', '^submodule\..*\.path$') -Capture) -join "`n"
            $declaredSet = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
            foreach ($record in $records.Split([char]0)) {
                if ($record -eq '') { continue }
                $declaredPath = $record.Substring($record.IndexOf("`n") + 1)
                if (-not $declaredSet.Add($declaredPath)) {
                    throw 'Duplicate paths in root .gitmodules'
                }
            }
            foreach ($path in $submodules) {
                $null = Resolve-OwnedPath $path 'submodule'
                if (-not $declaredSet.Contains($path)) {
                    throw "Submodule is not declared in root .gitmodules: $path"
                }
                $entry = (Invoke-Checked git @('--literal-pathspecs', 'ls-files', '-z', '--stage', '--', $path) -Capture) -join "`n"
                $entries = [Collections.Generic.List[string]]::new()
                foreach ($item in $entry.Split([char]0)) {
                    if ($item -ne '') { $entries.Add($item) }
                }
                if ($entries.Count -ne 1 -or -not $entries[0].StartsWith('160000 ') -or
                    $entries[0].Substring($entries[0].IndexOf("`t") + 1) -cne $path) {
                    throw "Declared submodule is not a direct root gitlink: $path"
                }
            }
            if ($Phase -in @('Dependencies', 'Build') -and $env:CI_PREPARE_PROTECTED_CHECKOUT -cne 'true' -and $env:CI_PREPARE_DEPENDENCIES_READY -cne 'true') {
                Invoke-Checked git (@('--literal-pathspecs', '-c', 'protocol.file.allow=never', '-c', 'submodule.recurse=false',
                    'submodule', 'update', '--init', '--checkout', '--') + $submodules)
            }
        }
        finally {
            if ($pushedWorkspace) {
                Pop-Location
            }
        }
    }
    if ($Phase -in @('Validate', 'Dependencies')) {
        exit 0
    }
    $nugetConfig = [IO.Path]::GetFullPath([IO.Path]::Combine($PSScriptRoot, '../../NuGet.ci.Config'))
    $flags = @('-noAutoResponse', '-p:Configuration=Release', '-warnaserror',
        '-p:UseHexalithProjectReferences=false', '-p:ShouldUnsetParentConfigurationAndPlatform=false',
        '-p:NuGetAudit=true', '-p:NuGetAuditMode=all', '-p:NuGetAuditLevel=low', "-p:RestoreConfigFile=$nugetConfig",
        '-p:EnableNETAnalyzers=true', '-p:RunAnalyzers=true', '-p:RunAnalyzersDuringBuild=true')
    $env:DOTNET_CLI_UI_LANGUAGE = 'en-US'
    $env:DOTNET_NOLOGO = '1'
    $currentDirectory = [IO.Path]::TrimEndingDirectorySeparator([IO.Path]::GetFullPath($PWD.ProviderPath))
    $pushedModule = $currentDirectory -cne $moduleRoot
    if ($pushedModule) {
        Push-Location -LiteralPath $moduleRoot
    }
    try {
        Invoke-Checked dotnet (@('restore', $solution) + $flags)
        Invoke-Checked dotnet (@('build', $solution, '--no-restore') + $flags)
        if ($additionalProjects.Count -gt 0) {
            $members = @(Invoke-Checked dotnet @('sln', $solution, 'list') -Capture)
            if ($members.Count -lt 2 -or $members[0].Trim() -cne 'Project(s)' -or
                $members[1].Trim() -notmatch '^-+$') {
                throw 'Unsupported solution membership output for additional test preparation'
            }
            $solutionDirectory = [IO.Path]::GetDirectoryName($solution)
            $memberPaths = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
            for ($i = 2; $i -lt $members.Count; $i++) {
                $null = $memberPaths.Add([IO.Path]::GetFullPath([IO.Path]::Combine($solutionDirectory, $members[$i].Trim().Replace('\', '/'))))
            }
            foreach ($project in $additionalProjects) {
                if ($memberPaths.Contains($project)) { continue }
                Invoke-Checked dotnet (@('restore', $project) + $flags)
                Invoke-Checked dotnet (@('build', $project, '--no-restore') + $flags)
            }
        }
    }
    finally {
        if ($pushedModule) {
            Pop-Location
        }
    }
    exit 0
}
catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
