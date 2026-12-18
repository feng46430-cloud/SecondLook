using System;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text.Json;

namespace SecondLook;

// All state is accessed on the dispatcher. Only counters cross the disk boundary.
// A window starts on a verified empty composer, never from a historical answer.
internal sealed class UsageRhythm
{
    const int Limit=180, Shown=Limit+1, Expanded=Shown+1, Timely=Expanded+1,
        Quiet=Timely+1, Waiting=Quiet+1, Other=Waiting+1, Late=Other+1, Size=Late+1;
    static readonly byte[] Salt="SecondLook.rhythm.v1"u8.ToArray();
    readonly string file,flag;
    int[] bins=new int[Size];
    bool damaged;
    public bool Enabled {get;private set;}
    public string? Warning {get;private set;}
    public int Samples=>bins.Take(Limit+1).Sum();
    public int Deliveries=>bins[Shown];
    public int Opens=>bins[Expanded];
    public int InTime=>bins[Timely];
    public int Pending=>bins[Waiting];
    public int Remaining(int seconds)=>bins.Take(Limit+1).Skip(Math.Clamp(seconds,0,Limit)+1).Sum();

    internal UsageRhythm(string directory){
        file=Path.Combine(directory,"rhythm-v1.bin");
        flag=Path.Combine(directory,"rhythm.enabled");
        try{
            Enabled=File.Exists(flag) && File.ReadAllText(flag)=="1";
            if(!File.Exists(file))return;
            var bytes=ProtectedData.Unprotect(File.ReadAllBytes(file),Salt,DataProtectionScope.CurrentUser);
            var data=JsonSerializer.Deserialize<int[]>(bytes);
            if(data==null || data.Length!=Size || data.Any(x=>x<0 || x>10000000) ||
                data[Expanded]>data[Shown] || data[Timely]>data[Shown] ||
                data.Take(Limit+1).Sum()!=data.Skip(Timely).Sum())throw new InvalidDataException();
            bins=data;
        }catch{
            Warning="旧统计无法核实，已暂停采样。清除后可重新开启。";
            damaged=true;Enabled=false;
        }
    }
    static void Write(string path,byte[] bytes){
        Directory.CreateDirectory(Path.GetDirectoryName(path)!);
        var temp=path+".tmp";
        try{File.WriteAllBytes(temp,bytes);File.Move(temp,path,true);}
        finally{if(File.Exists(temp))File.Delete(temp);}
    }
    void Save(){
        try{
            Write(file,ProtectedData.Protect(JsonSerializer.SerializeToUtf8Bytes(bins),Salt,DataProtectionScope.CurrentUser));
            Warning=null;
        }catch{Warning="统计暂时只在本次运行有效，写入本机失败。";}
    }
    public void Enable(bool on){
        Reset();
        if(on && damaged)throw new InvalidDataException();
        if(on)Write(flag,new byte[]{49});
        else if(Directory.Exists(Path.GetDirectoryName(flag)))File.Delete(flag);
        Enabled=on;
    }
    public void Clear(){
        Reset();
        if(Directory.Exists(Path.GetDirectoryName(file))){
            File.Delete(file);
            File.Delete(file+".tmp");
            if(damaged)File.Delete(flag);
        }
        Array.Clear(bins);
        damaged=false;Warning=null;
    }

    long? since,completed,shown;
    bool opened;
    enum Status { Unknown, Checking, Silent, Suggested }
    Status status;
    public int Epoch {get;private set;}
    public void Reset(){
        since=completed=shown=null;
        status=Status.Unknown;opened=false;
        Epoch++;
    }
    public void Empty(long now){
        if(Enabled)since??=now;
    }
    public void InvalidateCompletion(){
        if(completed!=null)Reset();
    }
    public void Completion(long? when,long now){
        if(!Enabled || since is not long start || when is not long stamp || stamp<start ||
           stamp>now || now-stamp>Limit*1000 || stamp==completed)return;
        completed=stamp;
        shown=null;opened=false;status=Status.Unknown;
    }
    public void Checking(){if(completed!=null)status=Status.Checking;}
    public void Reviewed(bool suggested){
        if(completed!=null)status=suggested?Status.Suggested:Status.Silent;
    }
    public void Display(long now,bool expanded){
        if(!Enabled || completed is not long at || status!=Status.Suggested ||
           now<at || now-at>Limit*1000)return;
        bool changed=false;
        if(shown==null){shown=now;bins[Shown]++;changed=true;}
        if(expanded && !opened){opened=true;bins[Expanded]++;changed=true;}
        if(changed)Save();
    }
    public bool NeedsCompletion=>Enabled && since!=null && completed==null;
    public void Input(long now){
        if(since==null)return;
        if(Enabled && completed is long at && now>=at && now-at<=Limit*1000){
            // Ceil gives a strict comparison against whole-second deadlines.
            bins[(int)((now-at+999)/1000)]++;
            bins[status switch {
                Status.Silent=>Quiet, Status.Checking=>Waiting,
                Status.Suggested=>shown is long sent && sent<now?Timely:Late,
                _=>Other
            }]++;
            Save();
        }
        Reset();
    }

    public string Summary {
        get{
            string median="尚无完整间隔";
            if(Samples>0){
                int middle=Enumerable.Range(0,Limit+1).First(s=>Remaining(s)<=Samples/2);
                median=middle==0?"约 0 秒":$"中位约 {middle-1}–{middle} 秒";
            }
            return $"主答结束到首次输入　{Samples} 次，{median}。\n"+
                $"下一次输入前已出现 {InTime} 次，已有建议但没赶上 {bins[Late]} 次。\n"+
                $"输入时还在核查 {Pending} 次，无需提示 {bins[Quiet]} 次，未判定 {bins[Other]} 次。\n"+
                $"共显示 {Deliveries} 条，展开查看 {Opens} 条。显示与展开也包含未继续输入的情况。";
        }
    }
}
