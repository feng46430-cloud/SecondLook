using System;
using System.Collections.Generic;
using System.IO;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using Forms=System.Windows.Forms;

namespace SecondLook;

internal sealed record PulseCandidate(string key,long started,int age,string draft);

internal sealed partial class LiveFlow
{
    readonly HashSet<string> pulseSeen=new();
    CancellationTokenSource? pulseJob;
    string? pulseKey,pulseText,lastPulseDraft;
    long pulseSince,lastPulseAt,pulseUntil;
    long pulseVerified;
    int pulseRequested,pulseDisplayed;
    bool pulseShown;
    RunTrace? pulseTrace;
    internal bool PulseEnabled {get;private set;}
    internal string PulseSummary=>$"直发灵感 · 试用{(PulseEnabled?"已开启":"已关闭")}，请求 {pulseRequested} 次，展示 {pulseDisplayed} 次（单独计数）。\n";
    internal void EnablePulse(bool enabled){
        DropPulse();
        PulseEnabled=enabled;
        pulseSince=WallMs;
    }
    internal void DropPulse(){
        pulseTrace?.Retire();pulseTrace=null;
        var job=pulseJob;
        pulseKey=pulseText=null;
        pulseShown=false;
        pulseJob=null;
        job?.Cancel();
    }
    internal bool ClaimPulse(PulseCandidate c,long now,IntPtr? window=null){
        if(!PulseEnabled || c.key?.Length!=64 || c.draft?.Length!=64 ||
           c.age<0 || c.age>12000 || c.started<pulseSince || c.started>now ||
           now-c.started>12000 || pulseSeen.Contains(c.key))return false;
        if(pulseSeen.Count>=512)pulseSeen.Clear();
        pulseSeen.Add(c.key);
        // A request for this exact draft is already in the normal path.
        if(submitted==c.draft && Environment.TickCount64-lastStart<60000)return false;
        if(lastPulseDraft==c.draft && now-lastPulseAt<90000)return false;
        return window!=voicedWindow || c.started>voicedUntil;
    }
    IntPtr voicedWindow;
    long voicedUntil;
    internal void VoiceShown(IntPtr window){
        voicedWindow=window;voicedUntil=WallMs+10000;
    }
    void TrackPulse(PulseCandidate? candidate,Anchor box,ThreadRef item,string model){
        if(candidate==null || pulseKey!=candidate.key)DropPulse();
        if(candidate!=null && candidate.key==pulseKey)pulseVerified=Environment.TickCount64;
        if(candidate==null || pulseKey!=null || box.Text!="" || !ClaimPulse(candidate,WallMs,box.Window))return;
        pulseKey=candidate.key;
        pulseJob=new CancellationTokenSource(19000);
        _=Suggest(candidate,box,item,model,pulseJob);
    }
    async Task Suggest(PulseCandidate c,Anchor box,ThreadRef item,string model,CancellationTokenSource job){
        var trace=ReviewLedger.Start(Track.直发,item.provider);
        bool Valid()=>job==pulseJob && !job.IsCancellationRequested && pulseKey==c.key &&
            PulseEnabled && thread==item && CanWatch(item) && IsHere(box) && NativeBox.GetForegroundWindow()==box.Window;
        try{
            var ct=job.Token;
            var current=await Task.Run(()=>NativeBox.Empty(box.Window,box),ct);
            if(!Valid() || current==null || !IsHere(current))return;
            lastPulseDraft=c.draft;lastPulseAt=WallMs;
            trace?.Mark(Step.请求);pulseRequested++;
            var idea=await client.Idea(item,model,c.key,ct);
            if(!Valid())return;
            if(string.IsNullOrWhiteSpace(idea) || idea.Length>42){trace?.Mark(Step.过滤);return;}
            current=await Task.Run(()=>NativeBox.Empty(box.Window,box),ct);
            if(!Valid() || current==null || !IsHere(current))return;
            // A primary reply or a steer may have landed during native confirmation.
            var fresh=await client.Probe(item,model,false,ct);
            if(!Valid() || fresh.candidate?.key!=c.key)return;
            pulseTrace=trace;
            trace?.Text(idea,null,item.id);
            trace?.Mark(Step.待展示);
            pulseText=idea;
            pulseVerified=Environment.TickCount64;
            pulseUntil=Environment.TickCount64+20000;
            nextCheck=0;
        }catch{if(!job.IsCancellationRequested)trace?.Mark(Step.失败); /* Never change normal answer review or retry automatically. */ }
        finally{
            trace?.Finish(job.IsCancellationRequested,job==pulseJob && job.IsCancellationRequested);
            if(pulseJob==job){
                pulseJob=null;
                if(pulseText==null)pulseKey=null;
            }
            job.Dispose();
        }
    }
    internal string? PulseFor(Anchor box){
        if(pulseText==null)return null;
        if(!IsHere(box) || box.Text!="" || !CanWatch(thread) || Waiting || Environment.TickCount64>=pulseUntil ||
           Environment.TickCount64-pulseVerified>1600){
            DropPulse();return null;
        }
        return pulseText;
    }
    internal void PulseShown(){
        if(pulseText!=null && !pulseShown){pulseTrace?.Mark(Step.展示);pulseDisplayed++;pulseShown=true;}
    }
}

public partial class App
{
    void AddPulseSwitch(Forms.ContextMenuStrip menu){
        var flag=Path.Combine(Path.GetDirectoryName(OptionsFile)!,"direct-idea.enabled");
        try{live.EnablePulse(File.Exists(flag) && File.ReadAllText(flag)=="1");}
        catch{live.EnablePulse(false);}
        var toggle=new Forms.ToolStripMenuItem("直发灵感 · Codex（可能多用一次额度）"){
            Checked=live.PulseEnabled,CheckOnClick=true,
            ToolTipText="需开启实时、答后与 Codex 前文。向同平台模型发送刚提交的开放问题。语音和键盘直发均可能触发，不录音。"
        };
        toggle.Click+=(_,_)=>{
            bool on=toggle.Checked;
            try{
                if(on){Directory.CreateDirectory(Path.GetDirectoryName(flag)!);File.WriteAllBytes(flag,new byte[]{49});}
                else File.Delete(flag);
            }catch{
                if(on)toggle.Checked=on=false;
                tray?.ShowBalloonTip(4000,"另想","开关未能保存，已关闭本次直发灵感。重启前请核对本机权限。",Forms.ToolTipIcon.Warning);
            }
            live.EnablePulse(on);
            nudge?.Hide();
        };
        menu.Items.Add(toggle);
    }
}
