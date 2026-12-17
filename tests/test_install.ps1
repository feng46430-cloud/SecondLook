# Offline release smoke. Read a disposable Git config and simulate the HTTP response.
param([Parameter(Mandatory=$true)][string]$Archive)
$ErrorActionPreference='Stop'
$root=(Get-Item -LiteralPath "$PSScriptRoot\..").FullName
$release=Get-Content -LiteralPath "$root\release.json" -Raw | ConvertFrom-Json
$tag='v'+$release.version
$entry="$root\Install.ps1"
$binary=(Get-Item -LiteralPath $Archive).FullName
if ((Get-FileHash -LiteralPath $binary).Hash -ne $release.sha256) {throw 'Supply the release matching release.json'}
if (Test-Path -LiteralPath "$root\SecondLook-$tag-win-x64.zip") {throw 'Run in a clean checkout.'}
$fixture=@{
    expected="https://github.com/example/SecondLook/releases/download/$tag/SecondLook-$tag-win-x64.zip"
    count=0
    last=''
    response='ok'
}
function Invoke-WebRequest {
    param([string]$Uri,[string]$OutFile,[switch]$UseBasicParsing,[int]$TimeoutSec)
    $fixture.count++
    $fixture.last=$Uri
    if ($Uri -cne $fixture.expected) {throw "Unexpected request: $Uri"}
    if ($fixture.response -eq 'missing') {throw '404'}
    if ($fixture.response -eq 'bad') {[IO.File]::WriteAllText($OutFile,'corrupt');return}
    Copy-Item -LiteralPath $binary -Destination $OutFile
}
function Assert-InstallFailure([string]$pattern) {
    try {& $entry -CheckOnly | Out-Null} catch {
        if ($_.Exception.Message -notmatch $pattern) {throw}
        return
    }
    throw "Expected failure: $pattern"
}
$originalRoot=$root
$root=Join-Path ([IO.Path]::GetTempPath()) ('CloneSmoke-'+[guid]::NewGuid().ToString('N'))
$root=(New-Item -ItemType Directory -Path $root).FullName
try {
Copy-Item -LiteralPath $entry,"$originalRoot\release.json" -Destination $root
$entry="$root\Install.ps1"
git.exe init -q $root
if ($LASTEXITCODE) {throw 'git init failed'}
function Set-FixtureOrigin($value){
    git.exe -C $root config --local remote.origin.url $value
    if ($LASTEXITCODE) {throw 'git config failed'}
}
foreach($address in @('https://github.com/example/SecondLook.git','git@github.com:example/SecondLook.git','ssh://git@github.com/example/SecondLook/')) {
    Set-FixtureOrigin $address
    $before=$fixture.count
    $result=& $entry -CheckOnly
    if ($fixture.count -ne ($before+1) -or $fixture.last -cne $fixture.expected -or !(($result[-1] | ConvertFrom-Json).engine)) {throw "Failed: $address"}
}
$fixture.response='bad'
Assert-InstallFailure 'SHA-256 mismatch'
$fixture.response='missing'
Assert-InstallFailure 'Cannot download'
$before=$fixture.count
foreach($address in @('https://github.com.example.test/example/SecondLook','https://github.com/example/SecondLook/extra','https://github.com/example/..')) {
    Set-FixtureOrigin $address
    Assert-InstallFailure 'Expected a github.com origin'
}
& $entry -Archive $binary -CheckOnly
if ($fixture.count -ne $before) {throw 'Unexpected network request'}
'PASS HTTPS, SSH, exact asset, corrupt ZIP, missing release, invalid origins, offline archive'

} finally {
    if ((Split-Path -Parent $root) -eq ([IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\')) -and
        (Split-Path -Leaf $root) -match '^CloneSmoke-[0-9a-f]{32}$') {
        Remove-Item -LiteralPath $root -Recurse -Force
    }
}
