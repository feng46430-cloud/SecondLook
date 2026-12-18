# Windows x64, .NET 10 SDK, Windows SDK (.NET Framework tools).
$ErrorActionPreference='Stop'
$root=(Get-Item -LiteralPath "$PSScriptRoot\..").FullName
Push-Location -LiteralPath $root
try {
    $env:DOTNET_CLI_TELEMETRY_OPTOUT='1'
    $runtime='10.0.16'
    $version='1.0.0-rc.2'
    $zip="$root\local\cache\python.zip"
    $temp="$root\local\build-$([guid]::NewGuid().ToString('N'))"
    $pub="$temp\publish"
    $pkg="$temp\SecondLook"
    $engine="$pkg\engine"
    $dist="$root\local\dist"
    foreach ($dir in @("$root\local\cache",$dist,$engine,"$pkg\licenses")) {[void][IO.Directory]::CreateDirectory($dir)}
    if (!(Test-Path -LiteralPath $zip)) {
        Invoke-WebRequest -UseBasicParsing -Uri 'https://www.python.org/ftp/python/3.14.11/python-3.14.11-embed-amd64.zip' -OutFile "$temp\python.zip"
        Move-Item -LiteralPath "$temp\python.zip" -Destination $zip
    }
    if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne '52B9775FE08EB7344068FB2EA161482CD78FDCCBBE921603271CD60AAAEC5964') {throw 'Python package SHA256 mismatch'}
    dotnet publish SecondLook.csproj -c Release -r win-x64 --self-contained true /p:RuntimeFrameworkVersion=$runtime /p:PublishSingleFile=true /p:IncludeNativeLibrariesForSelfExtract=true /p:DebugType=None /p:PathMap="$root=/_/src" --source https://api.nuget.org/v3/index.json --nologo -o $pub
    if ($LASTEXITCODE) {throw 'Build failed'}
    Copy-Item -LiteralPath "$pub\SecondLook.exe","$pub\SecondLook.Voice.exe" -Destination $pkg
    Get-ChildItem -LiteralPath $pub -File | Where-Object Extension -in '.py','.json','.txt' | Copy-Item -Destination $engine
    Expand-Archive -LiteralPath $zip -DestinationPath "$engine\python"
    [IO.File]::WriteAllLines("$engine\python\python314._pth",[string[]]@('python314.zip','.','..'),[Text.Encoding]::ASCII)
    $nuget=if ($env:NUGET_PACKAGES) {$env:NUGET_PACKAGES} else {"$HOME\.nuget\packages"}
    Copy-Item -LiteralPath "$nuget\microsoft.netcore.app.runtime.win-x64\$runtime\LICENSE.TXT" -Destination "$pkg\licenses\dotnet.txt"
    Copy-Item -LiteralPath "$nuget\microsoft.netcore.app.runtime.win-x64\$runtime\THIRD-PARTY-NOTICES.TXT" -Destination "$pkg\licenses\dotnet-third-party.txt"
    Copy-Item -LiteralPath "$nuget\microsoft.windowsdesktop.app.runtime.win-x64\$runtime\LICENSE" -Destination "$pkg\licenses\desktop.txt"
    Copy-Item -LiteralPath 'LICENSE','PRIVACY.md','THIRD_PARTY_NOTICES.md','START.txt','tools\Install.ps1' -Destination $pkg
    $lines=foreach($file in Get-ChildItem -LiteralPath $pkg -File -Recurse | Sort-Object FullName) {
        (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash+'  '+$file.FullName.Substring($pkg.Length+1).Replace('\','/')
    }
    [IO.File]::WriteAllLines("$pkg\payload.sha256",[string[]]$lines,[Text.Encoding]::ASCII)
    & "$pkg\Install.ps1" -CheckOnly
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive="$dist\SecondLook-v$version-win-x64.zip"
    [IO.Compression.ZipFile]::CreateFromDirectory($pkg,"$temp\out.zip",[IO.Compression.CompressionLevel]::Optimal,$true)
    Copy-Item -LiteralPath "$temp\out.zip" -Destination $archive -Force
    Get-FileHash -LiteralPath $archive -Algorithm SHA256 | Format-List
} finally {Pop-Location}
