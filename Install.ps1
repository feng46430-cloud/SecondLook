# Windows PowerShell 5.1 / PowerShell 7. Run from a trusted checkout.
[CmdletBinding(DefaultParameterSetName='Source')]
param(
    [Parameter(ParameterSetName='Release',Mandatory=$true)][string]$Archive,
    [Parameter(ParameterSetName='Source')][switch]$FromSource,
    [switch]$CheckOnly,
    [switch]$NoStart
)
$ErrorActionPreference='Stop'
if ($env:OS -ne 'Windows_NT' -or ![Environment]::Is64BitOperatingSystem) {throw 'Windows x64 required.'}
$release=Get-Content -Raw -LiteralPath "$PSScriptRoot\release.json" | ConvertFrom-Json
$version=[string]$release.version
if ($version -cnotmatch '^\d+\.\d+\.\d+(?:-rc\.\d+)?$') {
    throw 'Invalid release.json. Check the source of this checkout.'
}
$asset="SecondLook-v$version-win-x64.zip"
$work=Join-Path ([IO.Path]::GetTempPath()) ('SecondLook-'+[guid]::NewGuid().ToString('N'))
$work=(New-Item -ItemType Directory -Path $work).FullName
try {
    $sourceBuild=$PSCmdlet.ParameterSetName -eq 'Source'
    if ($sourceBuild) {
        if ($PSVersionTable.PSVersion.Major -lt 7 -or !(Get-Command dotnet.exe -ErrorAction SilentlyContinue) -or
            !(Test-Path -LiteralPath "$([Environment]::GetFolderPath('ProgramFilesX86'))\Reference Assemblies\Microsoft\Framework\.NETFramework\v4.8\System.Speech.dll") -or
            !(Test-Path -LiteralPath "$([Environment]::GetFolderPath('ProgramFilesX86'))\Microsoft SDKs\Windows\v10.0A\bin\NETFX 4.8 Tools\x64\TlbImp.exe")) {
            throw 'Building requires PowerShell 7, .NET 10 SDK and Windows SDK with NETFX 4.8 Tools and the .NET Framework 4.8 targeting pack. See BUILD.md.'
        }
        & "$PSScriptRoot\tools\build.ps1"
        $Archive="$PSScriptRoot\local\dist\$asset"
    } elseif ([string]$release.sha256 -notmatch '^[0-9a-f]{64}$') {
        throw 'No pinned package for this source revision. Omit -Archive to build from source.'
    }
    $path=(Get-Item -LiteralPath $Archive -ErrorAction Stop).FullName
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $folder=Join-Path $work 'unpacked'
    $lock=[IO.File]::Open($path,[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::Read)
    try {
        $actual=(Get-FileHash -InputStream $lock -Algorithm SHA256).Hash
        if (!$sourceBuild -and $actual -ne $release.sha256) {throw 'SHA-256 mismatch. No files extracted or installed.'}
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
