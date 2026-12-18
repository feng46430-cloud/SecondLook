# Stage explicitly selected source files only. No publishing.
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.IO.Compression.FileSystem
$root=(Get-Item -LiteralPath "$PSScriptRoot\..").FullName
$dist="$root\local\dist"
$bin="$dist\SecondLook-v1.0.0-rc.2-win-x64.zip"
$src="$dist\SecondLook-v1.0.0-rc.2-source.zip"
$hash=(Get-FileHash -LiteralPath $bin -Algorithm SHA256).Hash
$tmp="$root\local\pack-$([guid]::NewGuid().ToString('N'))"
$stage="$tmp\SecondLook"
$files=@'
.gitignore
.gitattributes
Install.ps1
release.json
tests/test_install.ps1
agy-readonly-settings.json
app.manifest
App.xaml
App.xaml.cs
BUILD.md
CodexClient.cs
Community.cs
compare.schema.json
compare.txt
context.py
continuity.py
directions.json
Directory.Build.props
discussion.schema.json
discussion.txt
doctor.py
DraftBridge.cs
experiment.schema.json
experiment.txt
LICENSE
live_codex.py
live.txt
LiveFlow.cs
MainWindow.xaml
MainWindow.xaml.cs
NativeBox.cs
Nudge.xaml
Nudge.xaml.cs
Perspective.cs
perspective.py
perspective.schema.json
perspective.txt
PRIVACY.md
RatingProfile.cs
README.md
review.py
review.schema.json
review.txt
SecondLook.csproj
SECURITY.md
Sketch.cs
START.txt
THIRD_PARTY_NOTICES.md
Tide.cs
Welcome.xaml
Welcome.xaml.cs
docs/brief.png
docs/full.png
docs/welcome.png
tools/build.ps1
tools/Install.ps1
tests/test_continuity.py
tests/test_public.py
tests/test_tide.py
tools/package.ps1
.github/workflows/verify.yml
tools/verify.py
AgyClient.cs
BuildVoiceStream.ps1
DictationGate.cs
DirectIdea.cs
NestedReview.cs
OutcomePractice.cs
PairObservation.cs
ReadScores.ps1
ReviewLedger.cs
RhythmWindow.xaml
RhythmWindow.xaml.cs
SCORING.md
ScoreWindow.xaml
ScoreWindow.xaml.cs
UsageRhythm.cs
VoiceEngine.cs
VoiceFollow.cs
VoiceStream.cs
live_agy.py
nesting.py
nesting.schema.json
outcome.txt
pulse.py
tests/test_agy.py
tests/test_growth.py
tests/test_nesting.py
tests/test_pulse.py
tests/test_rhythm.py
tests/test_standby.py
tests/test_trial.py
'@
foreach($rel in $files.Split([char]10)) {
    $rel=$rel.Trim()
    $file=Get-Item -LiteralPath "$root\$rel" -Force
    if ($file.Attributes -band [IO.FileAttributes]::ReparsePoint) {throw "Unexpected link: $rel"}
    [void][IO.Directory]::CreateDirectory((Split-Path -Parent "$stage\$rel"))
    Copy-Item -LiteralPath $file.FullName -Destination "$stage\$rel" -Force
}
$manifest=Get-Content -Raw -LiteralPath "$stage\release.json" | ConvertFrom-Json
if ($manifest.version -ne '1.0.0-rc.2') {throw 'Unexpected release version'}
$manifest.sha256=$hash
[IO.File]::WriteAllText("$stage\release.json",($manifest | ConvertTo-Json)+[Environment]::NewLine)
Copy-Item -LiteralPath "$stage\release.json" -Destination "$dist\release.json" -Force
$md=[IO.File]::ReadAllText("$stage\README.md")
[IO.File]::WriteAllText("$dist\README.md",$md)
$prompt=[regex]::Match($md,'(?s)\x60{3}text\s*(.*?)\x60{3}').Groups[1].Value
if (!$prompt.Contains('git clone') -or !$prompt.Contains($manifest.version)) {throw 'Check the installation prompt'}
[IO.File]::WriteAllText("$dist\AI-install.txt",$prompt,[Text.Encoding]::UTF8)
[IO.Compression.ZipFile]::CreateFromDirectory($stage,"$tmp\src.zip",[IO.Compression.CompressionLevel]::Optimal,$true)
Copy-Item -LiteralPath "$tmp\src.zip" -Destination $src -Force
$artifacts=foreach ($path in @($bin,$src,"$dist\release.json","$dist\README.md","$dist\AI-install.txt")){
    (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash+'  '+[IO.Path]::GetFileName($path)
}
[IO.File]::WriteAllLines("$dist\SHA256SUMS.txt",[string[]]$artifacts,[Text.Encoding]::ASCII)
$artifacts
