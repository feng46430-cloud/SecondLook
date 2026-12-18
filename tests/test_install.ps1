# Exercise the pinned package path in a disposable profile. Never start the app.
param([Parameter(Mandatory=$true)][string]$Archive)
$ErrorActionPreference='Stop'
$root=(Get-Item -LiteralPath "$PSScriptRoot\..").FullName
$release=Get-Content -LiteralPath "$root\release.json" -Raw | ConvertFrom-Json
$binary=(Get-Item -LiteralPath $Archive).FullName
$sha=(Get-FileHash -LiteralPath $binary).Hash
if ($release.sha256 -and $release.sha256 -ne $sha) {throw 'Unexpected package hash'}
$originalLocal=$env:LOCALAPPDATA
$originalRoaming=$env:APPDATA
$tempRoot=[IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\')
$fixture=(New-Item -ItemType Directory -Path "$tempRoot\SecondLookTest-$([guid]::NewGuid().ToString('N'))").FullName
try {
    $env:LOCALAPPDATA="$fixture\Local"
    $env:APPDATA="$fixture\Roaming"
    $dest="$env:LOCALAPPDATA\Programs\SecondLook\$($release.version)"
    $settings="$env:LOCALAPPDATA\SecondLook.Community"
    [void][IO.Directory]::CreateDirectory($settings)
    [IO.File]::WriteAllText("$settings\marker",'keep')
    Copy-Item -LiteralPath "$root\Install.ps1" -Destination $fixture
    $entry="$fixture\Install.ps1"
    function Set-ArchiveHash($value){
        $release.sha256=$value
        [IO.File]::WriteAllText("$fixture\release.json",($release | ConvertTo-Json))
    }
    function Assert-InstallFailure([string]$pattern){
        try{& $entry -Archive $binary -CheckOnly | Out-Null}
        catch{if($_.Exception.Message -notmatch $pattern){throw};return}
        throw "Expected failure: $pattern"
    }
    Set-ArchiveHash $null
    Assert-InstallFailure 'No pinned package'
    Set-ArchiveHash ('0'*64)
    Assert-InstallFailure 'SHA-256 mismatch'
    Set-ArchiveHash $sha
    $result=& $entry -Archive $binary -CheckOnly
    if((Test-Path -LiteralPath $dest) -or !(($result[-1] | ConvertFrom-Json).engine)){throw 'Check-only failed'}
    $link="$env:APPDATA\Microsoft\Windows\Start Menu\Programs\SecondLook $($release.version).lnk"
    foreach($attempt in 1,2){
        & $entry -Archive $binary -NoStart
        if(!(Test-Path -LiteralPath "$dest\SecondLook.exe") -or
           (New-Object -ComObject WScript.Shell).CreateShortcut($link).TargetPath -ne "$dest\SecondLook.exe"){throw 'Install failed'}
    }
    & "$dest\Install.ps1" -Remove
    if((Test-Path -LiteralPath $dest) -or (Test-Path -LiteralPath $link) -or
        !(Test-Path -LiteralPath "$settings\marker")){throw 'Uninstall failed'}
    'PASS missing hash, bad hash, check only, install twice, shortcut, remove, settings retained'
} finally {
    $env:LOCALAPPDATA=$originalLocal
    $env:APPDATA=$originalRoaming
    if ((Split-Path -Parent $fixture) -eq $tempRoot -and (Split-Path -Leaf $fixture) -match '^SecondLookTest-[0-9a-f]{32}$' -and
        !((Get-Item -LiteralPath $fixture).Attributes -band [IO.FileAttributes]::ReparsePoint)){
        Remove-Item -LiteralPath $fixture -Recurse -Force
    }
}
