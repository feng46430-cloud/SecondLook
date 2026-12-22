param(
    [switch]$RemoveData
)
$ErrorActionPreference = 'Stop'

$dataDir = Join-Path $env:LOCALAPPDATA 'SecondLook'
$installDir = Join-Path $dataDir 'app-v2'
$startupLnk = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup\SecondLook.lnk'

Get-Process SecondLook.v2 -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Milliseconds 300

if (Test-Path $startupLnk) {
    Remove-Item -Path $startupLnk -Force
    Write-Host "Removed startup shortcut: $startupLnk"
}
if (Test-Path $installDir) {
    Remove-Item -Path $installDir -Recurse -Force
    Write-Host "Removed install directory: $installDir"
}
if ($RemoveData -and (Test-Path $dataDir)) {
    Remove-Item -Path $dataDir -Recurse -Force
    Write-Host "Removed user data directory: $dataDir"
}
Write-Host "Uninstall complete."
