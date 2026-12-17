using System;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text.Json;

namespace SecondLook;

// Only aggregate counts are persisted. Neither the directory name nor text leaves the client.
internal sealed class RatingProfile
{
    static readonly string[] Modes={"oppose","reframe","drift","blind","choose"};
    static readonly string[] Names={"反对我","跳出去","跑偏了吗","共同盲点","如果是你"};
    readonly string file;
    readonly byte[] entropy;
    // Preserve the original ten explicit vote counters, then per-angle
    // copies, confirmations, resolutions, reversals, last decay day and opt-out.
    const int Span=5, Day=30, Off=31;
    int[] counts=new int[32];
    bool? vote;
    bool unreadable;
    static int Today=>(int)(DateTime.UtcNow-DateTime.UnixEpoch).TotalDays;
    public RatingProfile(string key)
    {
        entropy=Convert.FromHexString(key);
        if(entropy.Length!=32)throw new InvalidDataException();
        file=Path.Combine(Community.Data,"ratings-"+key+".bin");
        Read();
    }
    void Read()
    {
        try{
            unreadable=false;
            if(!File.Exists(file)){Array.Clear(counts);vote=null;return;}
            var data=ProtectedData.Unprotect(File.ReadAllBytes(file),entropy,DataProtectionScope.CurrentUser);
            var saved=JsonSerializer.Deserialize<int[]>(data);
            if(saved==null || (saved.Length!=10 && saved.Length!=32) || saved.Any(x=>x<0 || x>1000000))
                throw new InvalidDataException();
            Array.Resize(ref saved,32);
            counts=saved;
            if(counts[Day]>0){
                int periods=Math.Clamp((Today-counts[Day])/30,0,20);
                if(periods>0){
                    for(int i=10;i<Day;i++)counts[i]>>=periods;
                    counts[Day]=Today;
                }
            }
        }catch{unreadable=true;}
    }
    int Score(int i)
    {
        int votes=counts[i*2]-counts[i*2+1];
        // Copying does not prove success. One copy, a dismissal or mere
        // resolution cannot confer a preference. Explicit votes take priority.
        int support=counts[10+i]+counts[15+i]*2-counts[25+i]*2;
        return votes!=0?Math.Sign(votes)*10:counts[i*2+1]>0 || counts[Off]!=0?0:
            support<2?0:Math.Min(6,support);
    }
    int Best=>Enumerable.Range(0,Span).OrderByDescending(Score).FirstOrDefault(i=>Score(i)>0,-1);
    public string Preferred {get{Read();return !unreadable && Best>=0?Modes[Best]:"auto";}}
    public bool Learning {get{Read();return !unreadable && counts[Off]==0;}}
    int Total(int offset)=>counts.Skip(offset).Take(Span).Sum();
    public string Summary {
        get{
            Read();
            if(unreadable)return "本机记录不可读，已停用学习。";
            string label=Best>=0?$"同样合适时优先「{Names[Best]}」。":"暂无优先角度。";
            string stats=counts[Off]!=0?"自动学习已关。":
                $"近期信号 · 复制 {Total(10)}，后续支持 {Total(15)}，已解决 {Total(20)}，改判 {Total(25)}。";
            return $"本目录已有 {counts.Take(10).Sum()} 次评价。{label}\n{stats}";
        }
    }
    public void SetLearning(bool value)
    {
        Read();
        if(unreadable)throw new InvalidDataException();
        counts[Off]=value?0:1;
        if(!value)Array.Clear(counts,10,21);
        Save(counts);
    }
    public void Observe(string? mode,string? outcome)
    {
        // A failure to store statistics must never interrupt the user's copy.
        try{
            int i=Array.IndexOf(Modes,mode);
            int offset=outcome switch {"copy"=>10,"confirmed"=>15,"resolved"=>20,"reversed"=>25,_=>-1};
            if(i<0 || offset<0)return;
            Read();
            if(unreadable || counts[Off]!=0)return;
            if(counts[Day]==0)counts[Day]=Today;
            counts[offset+i]=Math.Min(64,counts[offset+i]+1);
            Save(counts);
        }catch{}
    }
    public void Rate(string mode,bool helpful)
    {
        Read();
        if(unreadable)throw new InvalidDataException();
        int offset=2*Array.IndexOf(Modes,mode);
        if(offset<0 || vote==helpful)return;
        var next=(int[])counts.Clone();
        if(vote.HasValue && next[offset+(vote.Value?0:1)]>0)next[offset+(vote.Value?0:1)]--;
        next[offset+(helpful?0:1)]++;
        Save(next);vote=helpful;
    }
    void Save(int[] next)
    {
        Directory.CreateDirectory(Path.GetDirectoryName(file)!);
        var tmp=file+".tmp";
        try{
            File.WriteAllBytes(tmp,ProtectedData.Protect(JsonSerializer.SerializeToUtf8Bytes(next),entropy,DataProtectionScope.CurrentUser));
            File.Move(tmp,file,true);
            counts=next;
        }finally{File.Delete(tmp);}
    }
    public void Reset()
    {
        Read();
        bool disabled=counts[Off]!=0;
        Array.Clear(counts);vote=null;unreadable=false;
        if(disabled){counts[Off]=1;Save(counts);}else File.Delete(file);
    }
}
