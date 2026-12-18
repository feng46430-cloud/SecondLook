using System;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Threading;
using Forms=System.Windows.Forms;

namespace SecondLook;

internal sealed class VoiceFollow
{
    readonly Dispatcher ui=Dispatcher.CurrentDispatcher;
    readonly Func<ProcessStartInfo> start;
    internal VoiceFollow(Func<ProcessStartInfo>? create=null){start=create??Installed;}
    internal static ProcessStartInfo Installed(){
        var setup=Worker();
        string path=Path.Combine(AppContext.BaseDirectory,"voice-zh");
        string exe=Path.Combine(path,"SecondLook.Stream.exe");
        if(Compatible(setup.FileName,path)){
            setup.FileName=exe;
            setup.WorkingDirectory=path;
        }
        return setup;
    }
    // A later base upgrade must not silently run an older decision engine
    // embedded in a leftover optional pack.
    internal static bool Compatible(string fallback,string pack){
        try{
            var marker=Path.Combine(pack,"ready");
            if(!File.Exists(marker) || !File.Exists(Path.Combine(pack,"SecondLook.Stream.exe")))return false;
            var hash=System.Security.Cryptography.SHA256.HashData(File.ReadAllBytes(fallback));
            return File.ReadAllText(marker)==Convert.ToHexString(hash);
        }catch{return false;}
    }
    internal static bool UsesStream=>Installed().FileName.EndsWith("SecondLook.Stream.exe",StringComparison.OrdinalIgnoreCase);
    internal static ProcessStartInfo Worker()=>new(Path.Combine(AppContext.BaseDirectory,"SecondLook.Voice.exe")){
        UseShellExecute=false,CreateNoWindow=true,RedirectStandardInput=true,RedirectStandardOutput=true,
        StandardOutputEncoding=Encoding.UTF8,StandardInputEncoding=new UTF8Encoding(false),
        WorkingDirectory=AppContext.BaseDirectory
    };
    RunTrace? trace;
    Process? worker;
    long started,lastProof,shownAt;
    int sessions,ready,ideas,failed,repeats;
    bool listening,shown,muted,reused,identified,withdrawn,readable;
    string? page,displayed;
    // Only a UIA row identity and the worker's fixed display copy. No draft,
    // microphone data, recognized text, conversation title or persistent state.
    sealed record Recent(IntPtr Window,string Page,string Copy,long Until);
    Recent? recent;
    internal const int RepeatMs=60000,ReadableMs=1500;
    internal void Prune(long now,bool enabled=true){
        if(!enabled || recent!=null && now>=recent.Until)recent=null;
        if(!enabled)page=null;
    }
    internal bool RequestIdentity(){
        if(!Active || identified || !listening || Prompted)return false;
        identified=true;
        return true;
    }
    string? idea;
    string state="尚未检测到前台 Codex 听写";
    long? delay,verifiedAfter;
    internal string Device {get;private set;}="";
    internal string Summary=>$"说话中 · {(UsesStream?"本机流式中文":"Windows 中文")}，听写 {sessions} 次，采集就绪 {ready} 次，提示 {ideas} 次，略过重复 {repeats} 次，异常 {failed} 次。\n"+
        (Device==""?"":Device+"。")+
        state+(delay==null?"":$"。最近从确认听写到显示 {delay/1000.0:F1} 秒")+
        (verifiedAfter==null?"":$"，显示后确认仍在听写 {verifiedAfter/1000.0:F1} 秒")+"\n";
    internal IntPtr Window {get;private set;}
    internal bool Active=>Window!=IntPtr.Zero;
    internal bool Prompted=>shown || muted || reused;
    internal bool Busy=>worker!=null;
    internal bool Expired(long now)=>Active && (now-lastProof>750 || now-started>90000);
    internal bool Muted=>muted;
    // Do not spend another polling interval waiting for a fresh recording
    // check after cold startup, a candidate, or a withdrawal.
    internal event Action? Recheck;
    internal void Note(string s){
        if(s=="")return;
        Device=s=="missing"?"未检测到默认麦克风，接回后自动检测":"";
        if(!Active && s!="idle" && s!="missing")state=s;
    }
    internal void Refresh(Anchor box,long proof){
        Device="";
        if(Active && Window!=box.Window)Stop();
        if(!Active){
            trace=ReviewLedger.Start(Track.听写,"local");
            Window=box.Window;started=proof;sessions++;listening=shown=muted=false;
            page=box.Page;identified=page!=null;
            displayed=null;reused=withdrawn=readable=false;
            state="已确认听写，正在启动本机识别";
            try{
                var p=worker=Process.Start(start())??throw new InvalidOperationException();
                p.OutputDataReceived+=(_,e)=>ui.BeginInvoke(()=>{
                    if(worker!=p || e.Data==null)return;
                    if(e.Data=="?"){Recheck?.Invoke();return;}
                    if(e.Data=="!"){
                        trace?.Mark(Step.就绪);listening=true;ready++;state="本机识别已就绪";
                    }else if(e.Data=="-"){trace?.Mark(Step.已撤销建议);idea=null;withdrawn=true;state="已撤回本次建议";}
                    else if(e.Data.StartsWith('+') && e.Data.Length is >1 and <=43 && !shown)idea=e.Data[1..];
                    else return;
                    Recheck?.Invoke();
                });
                p.BeginOutputReadLine();
                p.StandardInput.WriteLine("go");
            }catch{Fail();}
        }else if(worker!=null){
            page??=box.Page;
            try{
                if(worker.HasExited)Fail();
                else worker.StandardInput.WriteLine(".");
            }catch{Fail();}
        }
        lastProof=proof;
    }
    internal void Draw(Nudge screen,Anchor box,long now){
        if(!Active || muted || Window!=box.Window)return;
        Prune(now);
        if(!shown && !reused && idea!=null && recent is {} previous &&
           previous.Window==Window && previous.Page==page && previous.Copy==idea){
            trace?.Mark(Step.拦下重复);reused=true;repeats++;state="刚显示过同一句建议，本次只保留听写状态";
        }
        if(reused)idea=null;
        if(shown && now-shownAt>9000)idea=null;
        screen.ShowIdea(idea??"",worker==null?"另想 · 本机识别未就绪":listening?
            "另想 · 本机听写中":"另想 · 正在启动听写");
        Nudge.Place(screen,box);
        if(screen.IsVisible && !shown && idea!=null){
            trace?.Text(idea,null,page==null?null:Window.ToString()+page);
            trace?.Mark(Step.展示);
            displayed=idea;
            shown=true;shownAt=now;ideas++;delay=now-started;verifiedAfter=null;state="听写期间已显示建议";
        }
        if(shown && screen.IsVisible && idea!=null && lastProof-shownAt>=ReadableMs)readable=true;
    }
    void Fail(){trace?.Mark(Step.失败);failed++;state="本机识别启动失败或中途退出";CloseWorker();}
    void CloseWorker(){
        var old=worker;
        worker=null;idea=null;
        if(old==null)return;
        try{if(!old.HasExited)old.Kill();}catch{}
        old.Dispose();
    }
    internal void Dismiss(){trace?.Mark(Step.关闭);muted=true;state="已手动停止本次跟随";CloseWorker();}
    internal void Stop(LiveFlow? live=null){
        if(!Active)return;
        if(Prompted)live?.VoiceShown(Window);
        if(shown)verifiedAfter=Math.Max(0,lastProof-shownAt);
        if(readable && !withdrawn && displayed!=null && page!=null)
            recent=new Recent(Window,page,displayed,shownAt+RepeatMs);
        if(!Prompted && worker!=null)state=listening?"听写结束，未命中可提示的角度":"结束时识别尚未就绪";
        if(readable)trace?.Mark(Step.可读);
        if(!Prompted && worker!=null)trace?.Mark(listening?Step.沉默:Step.未就绪);
        trace=null;
        page=displayed=null;
        Window=IntPtr.Zero;CloseWorker();
    }
}

public partial class App
{
    readonly VoiceFollow voice=new();
    readonly DispatcherTimer voiceTimer=new(){Interval=TimeSpan.FromMilliseconds(180)};
    bool voiceEnabled,checkingVoice;
    IntPtr blockedUntilIdle;
    Nudge? speaking;
    bool Allowed=>voiceEnabled && automatic && !paused && !quiet && panel==null && !opening && parked==null;
    void EndVoice(){
        if(voice.Active)blockedUntilIdle=voice.Window;
        voice.Stop(live);
        speaking?.Hide();
    }
    void AddVoiceSwitch(Forms.ContextMenuStrip menu){
        string flag=Path.Combine(Path.GetDirectoryName(OptionsFile)!,"follow-voice.enabled");
        try{voiceEnabled=File.Exists(flag) && File.ReadAllText(flag)=="1";}catch{voiceEnabled=false;}
        const string label="说话中给想法 · 跟随 Codex 听写";
        var toggle=new Forms.ToolStripMenuItem(label+"（本机麦克风）"){
            Checked=voiceEnabled,CheckOnClick=true,
            ToolTipText="前台听写时同时使用默认麦克风。仅本机中文识别和短建议，不存音频或文字。切走、暂停或点击提示即停。需实时建议开启且允许自动展开。"
        };
        menu.Opening+=(_,_)=>toggle.Text=label+(!voiceEnabled?"（已关闭）":
            !automatic || quiet || paused?"（已暂停）":voice.Device!=""?"（未检测到默认麦克风）":"（本机麦克风）");
        toggle.Click+=(_,_)=>{
            bool on=toggle.Checked;
            try{
                Directory.CreateDirectory(Path.GetDirectoryName(flag)!);
                File.WriteAllText(flag,on?"1":"0");
            }catch{
                toggle.Checked=on=false;
                tray?.ShowBalloonTip(4000,"另想","无法保存。跟随已暂停，重启前请核对权限。",Forms.ToolTipIcon.Warning);
            }
            voiceEnabled=on;
            if(!on)EndVoice();
        };
        menu.Items.Add(toggle);
        voice.Recheck+=()=>CheckSpeech(null,EventArgs.Empty);
        voiceTimer.Tick+=CheckSpeech;
        voiceTimer.Start();
    }
    async void CheckSpeech(object? sender,EventArgs args){
        var hwnd=NativeBox.GetForegroundWindow();
        long now=Environment.TickCount64;
        if(voice.Active && (!Allowed || hwnd!=voice.Window || voice.Expired(now))){
            EndVoice();
        }
        voice.Prune(now,Allowed && live.CodexContext);
        if(!Allowed || checkingVoice || hwnd==IntPtr.Zero)return;
        checkingVoice=true;
        try{
            // At most one lookup after capture is ready, off the startup path.
            bool identify=live.CodexContext && voice.RequestIdentity();
            var (box,status)=await Task.Run(()=>DictationGate.Probe(hwnd,identify));
            if(!Allowed || box==null || NativeBox.GetForegroundWindow()!=hwnd || Environment.TickCount64-now>550){
                EndVoice();
                if((status=="idle" || status=="missing") && hwnd==blockedUntilIdle)blockedUntilIdle=IntPtr.Zero;
                if(Allowed && box==null)voice.Note(status);
                return;
            }
            if(hwnd==blockedUntilIdle)return;
            if(!voice.Active){
                live.ResetFor(StopReason.进入听写);nudge?.Hide();
                if(speaking==null){
                    speaking=new Nudge();
                    speaking.IdeaDismissed+=voice.Dismiss;
                }
            }
            voice.Refresh(box,now);
            voice.Draw(speaking!,box,Environment.TickCount64);
        }catch{EndVoice();}
        finally{checkingVoice=false;}
    }
}
