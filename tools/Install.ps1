# Per-user installation of a verified local release. No elevation, downloads or autostart.
[CmdletBinding()]
param([switch]$NoStart,[switch]$CheckOnly,[switch]$Remove)
$ErrorActionPreference='Stop'
if ($env:OS -ne 'Windows_NT' -or ![Environment]::Is64BitOperatingSystem) {throw 'Windows x64 required'}
$version='1.0.0-rc.2'
$dest=Join-Path $env:LOCALAPPDATA "Programs\SecondLook\$version"
$menu=Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'
$link=Join-Path $menu "SecondLook $version.lnk"
function Test-SecondLookFiles([string]$dir) {
    $list=Join-Path $PSScriptRoot 'payload.sha256'
    if (!(Test-Path -LiteralPath $list -PathType Leaf)) {throw 'Extract the entire release ZIP first.'}
    $files=@{}
    foreach($entry in [IO.File]::ReadAllLines($list)) {
        if ($entry -notmatch '^([A-Fa-f0-9]{64})  ([a-zA-Z0-9_./-]+)$' -or $entry.Contains('..')) {throw 'Invalid payload manifest'}
        $key=$Matches[2]
        if ($key.StartsWith('/') -or $files.ContainsKey($key)) {throw 'Invalid payload path'}
        $files[$key]=$Matches[1]
    }
    if (!$files.ContainsKey('SecondLook.exe') -or !$files.ContainsKey('engine/python/python.exe') -or !$files.ContainsKey('SecondLook.Voice.exe') -or !$files.ContainsKey('engine/live_agy.py') -or !$files.ContainsKey('engine/nesting.py')) {throw 'Incomplete payload'}
    if ((Get-Item -LiteralPath $dir).Attributes -band [IO.FileAttributes]::ReparsePoint) {throw 'Refusing linked directory'}
    foreach($item in Get-ChildItem -LiteralPath $dir -Recurse -Force) {
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {throw 'Links are not supported'}
        if ($item.PSIsContainer) {continue}
        $key=$item.FullName.Substring($dir.Length+1).Replace('\','/')
        if ($key -eq 'payload.sha256') {continue}
        if (!$files.ContainsKey($key) -or (Get-FileHash -LiteralPath $item.FullName -Algorithm SHA256).Hash -ne $files[$key]) {throw "Unexpected or changed file: $key"}
        $files.Remove($key)
    }
    if ($files.Count) {throw "Missing files: $($files.Count)"}
}
function Test-SecondLookEngine([string]$dir) {
    $result=& (Join-Path $dir 'engine\python\python.exe') -I -B -X utf8 (Join-Path $dir 'engine\doctor.py')
    if ($LASTEXITCODE -ne 0 -or !($result | ConvertFrom-Json).engine) {throw 'Offline check failed'}
    Write-Output $result
}
Test-SecondLookFiles $PSScriptRoot
if ($CheckOnly) {Test-SecondLookEngine $PSScriptRoot; return}
$exe=Join-Path $dest 'SecondLook.exe'
$running=Get-Process -Name SecondLook -ErrorAction SilentlyContinue | Where-Object {$_.Path -eq $exe}
if (Test-Path -LiteralPath $dest) {Test-SecondLookFiles $dest}
if ($Remove) {
    if ($running) {throw 'Exit SecondLook from the tray first'}
    if (Test-Path -LiteralPath $link) {
        if ((New-Object -ComObject WScript.Shell).CreateShortcut($link).TargetPath -ne $exe) {throw 'Shortcut points elsewhere'}
        Remove-Item -LiteralPath $link
    }
    if (Test-Path -LiteralPath $dest) {
        if ([IO.Path]::GetFullPath($dest) -ne $dest -or $dest -notlike '*\Programs\SecondLook\1.0.0-rc.2') {throw 'Unexpected destination'}
        Remove-Item -LiteralPath $dest -Recurse -Force
    }
    Write-Output 'Removed this version. Settings preserved.'
    return
}
if (!(Test-Path -LiteralPath $dest)) {
    $parent=Split-Path -Parent $dest
    [void][IO.Directory]::CreateDirectory($parent)
    $stage=Join-Path $parent ([guid]::NewGuid().ToString('N'))
    Copy-Item -LiteralPath $PSScriptRoot -Destination $stage -Recurse -Force
    Test-SecondLookFiles $stage
    Test-SecondLookEngine $stage
    [IO.Directory]::Move($stage,$dest)
} else {Test-SecondLookEngine $dest}
[void][IO.Directory]::CreateDirectory($menu)
$shortcut=(New-Object -ComObject WScript.Shell).CreateShortcut($link)
if ($shortcut.TargetPath -and $shortcut.TargetPath -ne $exe) {throw 'Existing shortcut belongs to another program'}
$shortcut.TargetPath=$exe
$shortcut.WorkingDirectory=$dest
$shortcut.Save()
Write-Output "Installed $exe"
if (!$NoStart -and !$running) {
    if (Get-Process -Name SecondLook -ErrorAction SilentlyContinue) {
        Write-Output 'Another copy is running. Exit it from the tray before opening this version.'
    } else {
        Start-Process -FilePath $exe -WorkingDirectory $dest
    }
}
