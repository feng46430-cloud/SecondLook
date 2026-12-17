# Windows PowerShell 5.1 / PowerShell 7. Run from a trusted checkout.
[CmdletBinding(DefaultParameterSetName='Release')]
param(
    [Parameter(ParameterSetName='Release')][string]$Archive,
    [Parameter(ParameterSetName='Source',Mandatory=$true)][switch]$FromSource,
    [switch]$CheckOnly,
    [switch]$NoStart
)
$ErrorActionPreference='Stop'
if ($env:OS -ne 'Windows_NT' -or ![Environment]::Is64BitOperatingSystem) {throw 'Windows x64 required.'}
$release=Get-Content -Raw -LiteralPath "$PSScriptRoot\release.json" | ConvertFrom-Json
$version=[string]$release.version
if ($version -cnotmatch '^\d+\.\d+\.\d+(?:-rc\.\d+)?$' -or [string]$release.sha256 -notmatch '^[0-9a-f]{64}$') {
    throw 'Invalid release.json. Check the source of this checkout.'
}
$asset="SecondLook-v$version-win-x64.zip"
$work=Join-Path ([IO.Path]::GetTempPath()) ('SecondLook-'+[guid]::NewGuid().ToString('N'))
$work=(New-Item -ItemType Directory -Path $work).FullName
try {
    if ($FromSource) {
        if ($PSVersionTable.PSVersion.Major -lt 7 -or !(Get-Command dotnet.exe -ErrorAction SilentlyContinue) -or
            !(Test-Path -LiteralPath "$([Environment]::GetFolderPath('ProgramFilesX86'))\Microsoft SDKs\Windows\v10.0A\bin\NETFX 4.8 Tools\x64\TlbImp.exe")) {
            throw 'Building requires PowerShell 7, .NET 10 SDK and Windows SDK with NETFX 4.8 Tools. See BUILD.md.'
        }
        & "$PSScriptRoot\tools\build.ps1"
        $Archive="$PSScriptRoot\local\dist\$asset"
    } elseif (!$Archive) {
        $localPackage=Join-Path $PSScriptRoot $asset
        if (Test-Path -LiteralPath $localPackage -PathType Leaf) {
            $Archive=$localPackage
        } else {
            if (!(Get-Command git.exe -ErrorAction SilentlyContinue) -or !(Test-Path -LiteralPath "$PSScriptRoot\.git")) {
                throw "No Git checkout. Pass -Archive with the path to $asset, or see BUILD.md."
            }
            $origin=& git.exe -C $PSScriptRoot config --local --get remote.origin.url
            if ($LASTEXITCODE -ne 0 -or $origin -isnot [string] -or
                $origin -notmatch '^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9_][A-Za-z0-9._-]*?)(?:\.git)?/?$') {
                throw "Expected a github.com origin. For a local clone use -Archive with $asset."
            }
            $url="https://github.com/$($Matches[1])/$($Matches[2])/releases/download/v$version/$asset"
            $Archive=Join-Path $work $asset
            Write-Output "Downloading $url"
            $ProgressPreference='SilentlyContinue'
            try {
                Invoke-WebRequest -Uri $url -UseBasicParsing -OutFile $Archive -TimeoutSec 180
            } catch {
                throw "Cannot download $asset. Check the connection and whether the v$version release includes this file. Use -Archive for a trusted local copy, or see BUILD.md for -FromSource."
            }
        }
    }
    $path=(Get-Item -LiteralPath $Archive -ErrorAction Stop).FullName
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $folder=Join-Path $work 'unpacked'
    $lock=[IO.File]::Open($path,[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::Read)
    try {
        $actual=(Get-FileHash -InputStream $lock -Algorithm SHA256).Hash
        if (!$FromSource -and $actual -ne $release.sha256) {throw 'SHA-256 mismatch. No files extracted or installed.'}
        Write-Output "SHA-256 $actual"
        [IO.Compression.ZipFile]::ExtractToDirectory($path,$folder)
    } finally {$lock.Dispose()}
    $entry=Join-Path $folder 'SecondLook\Install.ps1'
    if (!(Test-Path -LiteralPath $entry -PathType Leaf)) {throw 'Missing release installer.'}
    & $entry -NoStart:$NoStart -CheckOnly:$CheckOnly
} finally {
    $tmpRoot=[IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\')
    if ((Split-Path -Parent $work) -eq $tmpRoot -and (Split-Path -Leaf $work) -match '^SecondLook-[0-9a-f]{32}$' -and
        !((Get-Item -LiteralPath $work).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction Continue
    }
}
