# Optional local extension. Never download, listen or change user preferences here.

$ErrorActionPreference='Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
$pack=Join-Path $PSScriptRoot 'local/stream-build'
$source=Join-Path $PSScriptRoot 'local/zip-zh'
$cache=Join-Path $HOME '.nuget/packages'
$assets=@{
    'decoder.onnx'='06522AD63CEC0FDF6809F4E1DB9BB4F7D710C34582E3B35DB62AC60ECCAFAC7E'
    'encoder.int8.onnx'='5AC51E27981BB4DAB01BB9BE4958453BA50C3B61C063DDDA0EAB23FD3671AA4F'
    'joiner.int8.onnx'='B34584DC6F561089E1D747FEDEBB3765F2CAA72C927EF54D7CA55E5AE40A814B'
    'tokens.txt'='6193C7EA1C96D0D9A1E9652789B40D13A8A913B434A5451E93158F5A09FD6652'
}
[void][IO.Directory]::CreateDirectory($pack)
foreach($name in $assets.Keys){
    $path=Join-Path $source $name
    if((Get-FileHash -LiteralPath $path).Hash -ne $assets[$name]){throw "Unexpected model file $name"}
    Copy-Item -LiteralPath $path -Destination $pack -Force
}
foreach($lib in @('org.k2fsa.sherpa.onnx/1.13.8/lib/net40/sherpa-onnx.dll',
                  'org.k2fsa.sherpa.onnx.runtime.win-x64/1.13.8/runtimes/win-x64/native/onnxruntime.dll',
                  'org.k2fsa.sherpa.onnx.runtime.win-x64/1.13.8/runtimes/win-x64/native/sherpa-onnx-c-api.dll',
                  'naudio.core/2.2.1/lib/netstandard2.0/NAudio.Core.dll',
                  'naudio.winmm/2.2.1/lib/netstandard2.0/NAudio.WinMM.dll')){
    Copy-Item -LiteralPath (Join-Path $cache $lib) -Destination $pack -Force
}
$csc="$env:SystemRoot\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
$fx="${env:ProgramFiles(x86)}\Reference Assemblies\Microsoft\Framework\.NETFramework\v4.8"
$shared=@('/nologo','/codepage:65001','/optimize+','/platform:x64',"/r:$fx\System.Speech.dll","/r:$pack\sherpa-onnx.dll")
& $csc @shared "/r:$fx\Facades\netstandard.dll" "/r:$pack\NAudio.Core.dll" "/r:$pack\NAudio.WinMM.dll" /main:VoiceStream "/out:$pack\SecondLook.Stream.exe" VoiceStream.cs VoiceEngine.cs
if($LASTEXITCODE){throw 'Could not build offline worker'}

$voice=Join-Path $PSScriptRoot 'local/speech/SecondLook.Voice.exe'
if(!(Test-Path -LiteralPath $voice)){throw 'Build the base application first'}
& "$pack\SecondLook.Stream.exe" --check
if($LASTEXITCODE){throw 'Offline self-test failed'}
[IO.File]::WriteAllText("$pack\ready",(Get-FileHash -LiteralPath $voice).Hash)
} finally {Pop-Location}
