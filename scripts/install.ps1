param(
    [switch]$CreateStartupShortcut,
    [switch]$NoStart
)
$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path -Parent $PSScriptRoot
$releaseDir = Join-Path $repoRoot 'bin\Release\net10.0-windows'
$exeSrc = Join-Path $releaseDir 'SecondLook.v2.exe'
$uiSrc = Join-Path $repoRoot 'ui\index.html'
$installDir = Join-Path $env:LOCALAPPDATA 'SecondLook\app-v2'
$startupLnk = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup\SecondLook.lnk'

if (-not (Test-Path $exeSrc)) {
    throw "Build output not found: $exeSrc. Run 'dotnet build SecondLook.v2.csproj -c Release' first."
}
if (-not (Test-Path $uiSrc)) {
    throw "UI entry not found: $uiSrc"
}

Get-Process SecondLook.v2 -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Milliseconds 300

New-Item -ItemType Directory -Path $installDir -Force | Out-Null
Copy-Item -Path (Join-Path $releaseDir '*') -Destination $installDir -Recurse -Force

$uiDest = Join-Path $installDir 'ui'
New-Item -ItemType Directory -Path $uiDest -Force | Out-Null
Copy-Item -Path $uiSrc -Destination (Join-Path $uiDest 'index.html') -Force

if ($CreateStartupShortcut) {
    $wsh = New-Object -ComObject WScript.Shell
    $sc = $wsh.CreateShortcut($startupLnk)
    $sc.TargetPath = Join-Path $installDir 'SecondLook.v2.exe'
    $sc.WorkingDirectory = $installDir
    $sc.Save()
    Write-Host "Startup shortcut created: $startupLnk"
}

Write-Host "Installed SecondLook to: $installDir"
if (-not $NoStart) {
    Start-Process -FilePath (Join-Path $installDir 'SecondLook.v2.exe') -WorkingDirectory $installDir
    Write-Host "SecondLook started."
}
