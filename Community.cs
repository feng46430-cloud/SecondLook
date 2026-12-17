using System;
using System.Diagnostics;
using System.IO;

namespace SecondLook;

internal static class Community
{
    public static readonly string Local = Environment.GetEnvironmentVariable("LOCALAPPDATA") is string path && Path.IsPathFullyQualified(path)
        ? path : Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
    public static readonly string Data=Path.Combine(Local,"SecondLook.Community");
    public static readonly string Engine=Path.Combine(AppContext.BaseDirectory,"engine");
    public static readonly string Python=Path.Combine(Engine,"python","python.exe");
    public static bool Agy;
    public static string? Codex()
    {
        static bool Valid(string? p)=>p!=null && Path.IsPathFullyQualified(p) &&
            string.Equals(Path.GetFileName(p),"codex.exe",StringComparison.OrdinalIgnoreCase) && File.Exists(p);
        string? cli=Environment.GetEnvironmentVariable("CODEX_APP_RUNTIME_CLI_PATH");
        if(Valid(cli))return cli;
        string prefix=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),@"WindowsApps\OpenAI.Codex_");
        foreach(var name in new[]{"ChatGPT","Codex"})
        foreach(var proc in Process.GetProcessesByName(name)){
            using(proc)try{
                var file=proc.MainModule?.FileName;
                if(file==null || !file.StartsWith(prefix,StringComparison.OrdinalIgnoreCase))continue;
                var dir=Path.GetDirectoryName(file)!;
                cli=Path.Combine(dir,"resources","codex.exe");
                if(Valid(cli))return cli;
                if(Valid(file))return file;
            }catch{ /* Protected or already closed. */ }
        }
        var npm=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData),
            @"npm\node_modules\@openai\codex\node_modules\@openai\codex-win32-x64\vendor\x86_64-pc-windows-msvc\bin\codex.exe");
        if(Valid(npm))return npm;
        foreach(var dir in (Environment.GetEnvironmentVariable("PATH")??"").Split(';')){
            if(!Path.IsPathFullyQualified(dir)||dir.StartsWith(@"\\"))continue;
            cli=Path.Combine(dir,"codex.exe");
            if(Valid(cli))return cli;
        }
        return null;
    }
}
