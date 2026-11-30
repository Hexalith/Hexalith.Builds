#!/usr/bin/env pwsh
#Requires -Version 7.6

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot 'G4PackageQualification.functions.ps1')

$repositoryRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$sourceRevision = & git -C $repositoryRoot rev-parse HEAD
if ($LASTEXITCODE -ne 0) { throw 'Could not resolve the source fixture revision.' }

$fixtureRoot = 'test/fixtures/package-consumer'
$hiddenFixture = '.config/dotnet-tools.json'
$copyRoot = [IO.Directory]::CreateTempSubdirectory('hexalith-g4-fixtures-').FullName
try {
    $source = Join-Path $repositoryRoot $fixtureRoot
    $config = [IO.Directory]::CreateDirectory((Join-Path $copyRoot '.config'))
    [IO.File]::Copy((Join-Path $source 'NuGet.Config'), (Join-Path $copyRoot 'NuGet.Config'))
    $copiedFixture = Join-Path $copyRoot $hiddenFixture
    [IO.File]::Copy((Join-Path $source $hiddenFixture), $copiedFixture)
    if ($IsWindows) {
        $config.Attributes = $config.Attributes -bor [IO.FileAttributes]::Hidden
    }

    $files = @(Get-QualificationFixtureFiles -Directory $copyRoot)
    if ($files.Count -ne 2 -or $files.FullName -cnotcontains $copiedFixture) {
        throw "Fixture inventory must include both NuGet.Config and $hiddenFixture."
    }

    $matchedCount = Assert-TrackedFixtureBytesMatchHead -RepositoryRoot $repositoryRoot -SourceRevision $sourceRevision `
        -FixtureDirectory $copyRoot -RepositoryRelativeRoot $fixtureRoot
    if ($matchedCount -ne 2) { throw 'The byte proof must match both the visible and hidden fixture.' }

    [IO.File]::AppendAllText($copiedFixture, ' ')
    $mismatch = $null
    try {
        $null = Assert-TrackedFixtureBytesMatchHead -RepositoryRoot $repositoryRoot -SourceRevision $sourceRevision `
            -FixtureDirectory $copyRoot -RepositoryRelativeRoot $fixtureRoot
    }
    catch {
        $mismatch = $_.Exception.Message
    }
    if ($mismatch -cnotlike "*'$fixtureRoot/$hiddenFixture' working-tree bytes differ*") {
        throw "The byte proof must reject changes to $hiddenFixture. Observed: $mismatch"
    }

    Write-Host 'Passed hidden fixture inventory, tracked-byte match, and tracked-byte mismatch controls.'
}
finally {
    Remove-Item -LiteralPath $copyRoot -Recurse -Force
}
