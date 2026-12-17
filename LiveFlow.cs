using System;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace SecondLook;

// A preview belongs to one append-only edit. A focus change discards it.
internal sealed class LiveFlow
{
    internal const int PauseMs=550;
    const int CooldownMs=3500;
    const int EarlyPauseMs=320;
    const int EarlyLength=18;
    const int RefreshMs=5000;
    readonly CodexClient client=new();
    public bool CodexContext {get;set;}=true;
    public bool EarlyReview {get;set;}=true;
    public bool AfterAnswer {get;set;}=true;
    public bool WatchEnabled=>AfterAnswer && CodexContext;
    readonly System.Collections.Generic.HashSet<string> seen=new();
    CancellationTokenSource? watching;
    long nextCheck, lastOpinion=-CooldownMs, expires;
    string? answerId;
    Advice? opinion;
    public bool HasOpinion=>opinion!=null && expires>Environment.TickCount64;
    public event Action? Expired;
    public bool AgyContext {get;set;}
    bool Include(ThreadRef t)=>t.provider=="Codex"?CodexContext:AgyContext;
    bool Early=>EarlyReview && thread?.provider=="Codex";
    string? baseline, submitted, activeBody;
    long changedAt, lastStart=-CooldownMs, lastWarm=-RefreshMs;
    bool dirty,earlyUsed,finishing,earlyPending;
    sealed class Preview
    {
        public int Number;
        public int Length;
        public int InitialLength;
        public string? Final;
    }
    Preview? preview;
    const int PreviewLifetime=35000;
    Task? warming;
    CancellationTokenSource? pending;
    ThreadRef? thread;
    RatingProfile? ratings;
    public void Copied(Result result)
    {
        if(result.Thread==thread && !result.Counted){
            result.Counted=true;
            ratings?.Observe(result.Card.angle,"copy");
        }
    }
    Anchor? field;
    long nextLookup;
    public string State {get;private set;}="实时建议";
    bool checkingAnswer;
    public bool Waiting=>pending!=null || checkingAnswer;
    public int Seconds => checkingAnswer?(int)((Environment.TickCount64-lastOpinion)/1000):
        pending!=null && State!="正在核对"?(int)((Environment.TickCount64-lastStart)/1000):0;
    public string Caption=>checkingAnswer?"在看答复":State;

    // Keep exactly one result in memory. Never keep a second copy of the source.
    internal sealed record Result(ThreadRef Thread,string Key,string Model,Advice Card,long Until,string? Answer)
    {
        public string? Edit {get;set;}
        public bool Counted {get;set;}
    }
    Result? saved;
    void Discard()
    {
        saved=null;
        if(State is "有条建议" or "有个追问" or "可补一句"){State="实时建议";Detail=null;}
    }
    bool validating;
    long nextValidation;
    sealed record Check(string? contextTag);
    public event Action? DraftExpired;
    async Task<bool> SameHistory(Result card)
    {
        if(card.Card.contextTag==null)return true;
        using var timeout=new CancellationTokenSource(7000);
        var t=card.Thread;
        string? tag=t.provider=="Codex"?await client.ContextTag(t,timeout.Token):
            (await MainWindow.Python<Check>("review.py",new[]{"check"},
                new {t.provider,t.id,model=card.Model,page=t.title},timeout.Token)).contextTag;
        return tag==card.Card.contextTag;
    }
    async Task ValidateDisplayed(Result card)
    {
        validating=true;
        try{
            bool unchanged;
            try{unchanged=await SameHistory(card);}catch{unchanged=false;}
            if(unchanged || !ReferenceEquals(saved,card))return;
            Discard();
            DraftExpired?.Invoke();
        }finally{validating=false;}
    }
    public void Expire()
    {
        if(saved!=null && Environment.TickCount64>=saved.Until)Discard();
        if(opinion!=null && !HasOpinion)ForgetAnswer();
        if(!validating && saved is {Answer:null,Card.contextTag:not null} card &&
            Environment.TickCount64>=nextValidation && field!=null &&
            NativeBox.GetForegroundWindow()==field.Window){
            nextValidation=Environment.TickCount64+(card.Thread.provider=="Codex"?3000:6000);
            _=ValidateDisplayed(card);
        }
    }
    public Result? Find(Anchor box)
    {
        Expire();
        return saved is Result r && IsHere(box) && r.Thread==thread && box.Text!=null &&
               r.Key==Fingerprint(box.Text) && r.Answer==answerId?r:null;
    }
    public async Task<bool> Verify(Anchor box,Result result,bool alreadyOpen=false)
    {
        bool SameSource()=> ReferenceEquals(Find(box),result) ||
            (alreadyOpen && result.Answer==null && thread==result.Thread && IsHere(box)
                && box.Text!=null && result.Key==Fingerprint(box.Text));
        if(!SameSource())return false;
        try{
            var menu=await MainWindow.Python<ThreadRef[]>("context.py",new[]{"live",box.Platform});
            var found=menu.SingleOrDefault(x=>x.provider==box.Platform && x.title==box.Page);
            if(found==result.Thread && await SameHistory(result) &&
               (result.Answer==null || result.Answer==await client.Latest(found,CancellationToken.None)))
                return SameSource();
        }catch{}
        if(ReferenceEquals(saved,result))Discard();
        return false;
    }
    // Ignoring one card isn't a permanent preference. Remember only hashes
    // for this draft and forget them when switching conversations or sending.
    sealed record Dismissed(string Angle, string Why, string Change, string Draft, long Until);
    Dismissed? dismissed;
    string ContentKey(string text)=>Fingerprint(string.Concat(text.Where(char.IsLetterOrDigit)));
    public void Snooze(Result result)
    {
        if(!ReferenceEquals(result,saved) || result.Answer!=null)return;
        var a=result.Card;
        dismissed=new(a.angle??a.decision,ContentKey(a.why),ContentKey(a.change),
            ContentKey(a.draft),Environment.TickCount64+90000);
    }
    bool Repeated(Advice a)
    {
        if(dismissed is not {} d || d.Until<=Environment.TickCount64 ||
           d.Angle!=(a.angle??a.decision) || a.decision=="challenge")return false;
        return d.Draft==ContentKey(a.draft) ||
            (d.Why==ContentKey(a.why) && d.Change==ContentKey(a.change));
    }
    void Publish(Anchor box,string model,Advice advice)
    {
        if(thread==null || box.Text==null || !IsHere(box))return;
        bool insight=box.Text.Length==0;
        nextValidation=Environment.TickCount64+3000;
        saved=new Result(thread,Fingerprint(box.Text),model,advice,
            insight?expires:Environment.TickCount64+180000,insight?answerId:null);
        State=insight?"有个追问":advice.decision=="explore"?"可补一句":"有条建议";
        Detail="点击查看，3 分钟内可重新打开。不会再次请求模型。";
        if(!insight && Repeated(advice))return;
        Ready?.Invoke(box,model,advice);
    }
    public void StopCurrent()
    {
        if(!Waiting)return;
        StopWatching();Cancel();dirty=false;earlyUsed=finishing=false;
        State="已停止";Detail="已停止等待。继续编辑可再次复核，已提交的请求可能计入用量。";
    }
    public string? Detail {get;private set;}
    public event Action<Anchor,string,Advice>? Ready;
    public bool Eligible=>thread!=null;
    public Anchor? Expected=>thread==null?null:this.field;
    public bool IsHere(Anchor b)=>field!=null && field.Window==b.Window && field.Key==b.Key &&
        field.Page==b.Page && field.Platform==b.Platform;

    public void Reset(bool stopClient=false)
    {
        Discard();ForgetAnswer();
        Cancel();
        if(stopClient)client.Stop();
        dismissed=null;ratings=null;field=null;thread=null;baseline=null;dirty=false;
        earlyUsed=finishing=false;
        if(stopClient)warming=null;
        Detail=null;State="实时建议";nextLookup=0;
    }
    void Cancel()
    {
        var old=pending;pending=null;preview=null;activeBody=null;earlyPending=false;old?.Cancel();
    }
    void Warm(ThreadRef item)
    {
        lastWarm=Environment.TickCount64;
        warming=client.Prepare(item,CodexContext);
    }
    public async Task Bind(Anchor anchor)
    {
        if(!IsHere(anchor))Reset();
        else if(Environment.TickCount64<nextLookup)return;
        var bound=field=anchor with {Text=null};
        nextLookup=Environment.TickCount64+15000;
        if(string.IsNullOrWhiteSpace(anchor.Page)){
            State="手动建议";Detail="未读取到当前对话标题。请展开侧栏，或按 Ctrl Alt J 手动选择。";return;
        }
        ThreadRef? match=null;
        try{
            var list=await MainWindow.Python<ThreadRef[]>("context.py",new[]{"live",anchor.Platform});
            match=list.SingleOrDefault(t=>t.provider==anchor.Platform && t.title==anchor.Page);
        } catch {
            if(ReferenceEquals(bound,field)){
                Reset();State="手动建议";Detail="无法读取本机对话索引。请按 Ctrl Alt J 刷新。";
            }
            return;
        }
        if(!ReferenceEquals(bound,field))return;
        if(match!=thread){
            Discard();ForgetAnswer();
            Cancel();dismissed=null;baseline=null;dirty=false;thread=match;
            ratings=match?.profileKey is {Length:64} key?new RatingProfile(key):null;Detail=null;
            earlyUsed=finishing=false;
            if(match?.provider=="Codex"){
                // Let navigation settle before spending quota on an already
                // completed answer. New completions in a bound chat poll normally.
                nextCheck=Environment.TickCount64+1350;
                Warm(match);
            }
        }
        if(thread==null){State="手动建议";Detail="当前对话尚未收录、标题重复或模型不可用。按 Ctrl Alt J 手动选择。";}
    }
    void StopWatching()
    {
        checkingAnswer=false;
        var old=watching;watching=null;old?.Cancel();
    }
    void ForgetAnswer()
    {
        StopWatching();
        nextCheck=0;
        if(saved?.Answer!=null)Discard();
        answerId=null;
        if(opinion!=null){opinion=null;Expired?.Invoke();}
    }
    // Poll local completion metadata only. No model call until a new answer
    // and its original empty foreground composer are both confirmed.
    async Task Watch(Anchor box,ThreadRef item,CancellationTokenSource watcher)
    {
        try{
            var ct=watcher.Token;
            var id=await client.Latest(item,ct);
            if(ct.IsCancellationRequested || watching!=watcher)return;
            if(opinion!=null && (!HasOpinion || id!=answerId)){
                ForgetAnswer();
                return;
            }
            if(string.IsNullOrEmpty(id) || seen.Contains(id) ||
               Environment.TickCount64-lastOpinion<CooldownMs)return;
            var empty=await Task.Run(()=>NativeBox.Empty(box.Window,box),ct);
            if(empty==null || !IsHere(empty) || watching!=watcher || item!=thread)return;
            var preference=item.ReadPreference();
            if(seen.Count>=512)seen.Clear();
            seen.Add(id);
            lastOpinion=Environment.TickCount64;checkingAnswer=true;
            watcher.CancelAfter(35000);
            var data=new {item.provider,item.id,item.model,history=Array.Empty<Line>(),preference,
                          draft="",learned=ratings?.Preferred,live=true,page=box.Page,withContext=true,after=true,answerId=id};
            var result=await client.Review(data,ct);
            if(result.error!=null || ct.IsCancellationRequested)return;
            empty=await Task.Run(()=>NativeBox.Empty(box.Window,box),ct);
            if(empty==null || !IsHere(empty) || watching!=watcher || item!=thread ||
               NativeBox.GetForegroundWindow()!=box.Window || ct.IsCancellationRequested)return;
            if(result.outcome!=null)ratings?.Observe(result.priorAngle,result.outcome);
            if(result.decision=="keep")return;
            answerId=id;
            expires=Environment.TickCount64+180000;
            opinion=result with {observedAt=lastOpinion,readyAt=Environment.TickCount64};
            Publish(empty,item.model!,opinion);
        }catch(Exception){
            if(watching==watcher && opinion!=null)ForgetAnswer();
        }finally{
            if(watching==watcher){watching=null;checkingAnswer=false;}
            watcher.Dispose();
        }
    }
    // State holds a fingerprint while waiting, never a saved copy of the draft.
    string Fingerprint(string text)=>Convert.ToHexString(SHA256.HashData(
        Encoding.UTF8.GetBytes(thread?.id+"\n"+text)));
    // Trailing spaces and a single Chinese full stop after a Chinese character
    // are the only edits that may finish an in-flight sentence.
    bool SameBody(string text)
    {
        if(!Early || activeBody==null)return false;
        var s=text.TrimEnd();
        return Fingerprint(s)==activeBody ||
            (s.Length>=2 && s[^1]=='。' && s[^2] is >= '\u4e00' and <= '\u9fff' &&
             Fingerprint(s[..^1])==activeBody);
    }
    static int NormalWait(string value)=>"。？！?!…".Contains(value[^1])?PauseMs:PauseMs+300;
    // Start on committed Chinese prose only. No partial paths, code, numbers,
    // Latin IME composition or per-keystroke forwarding.
    bool CanPreview(string text)
    {
        if(HasOpinion || !Early || earlyUsed || finishing || text.Length<12 || text.Length>8000)return false;
        int han=0;
        bool clause=false;
        foreach(var ch in text){
            if(ch is >= '\u4e00' and <= '\u9fff')han++;
            else if("，。？！；、：“”‘’《》「」（）…".Contains(ch))clause|=han>=10;
            else if(!char.IsWhiteSpace(ch))return false;
        }
        return clause || han>=16;
    }
    void TryCommit(string text,long now)
    {
        var p=preview;
        if(p==null || p.Final!=null || p.Number==0 || pending==null)return;
        if(now-lastStart>PreviewLifetime){
            Cancel();dirty=true;submitted=null;return;
        }
        // No need to finalize the first snapshot immediately: it is already
        // being processed. Allow a short pause before the next clause.
        // A full stop can be inside a longer request. Don't spend the only
        // revision until the composer has actually remained unchanged.
        var wait=text.Length==p.InitialLength?1250:PauseMs;
        if(now-changedAt<wait)return;
        p.Final=text;
        submitted=baseline;earlyPending=false;
        State="正在看";Detail="正在核对最后补充的内容。";
        _=client.Commit(p.Number,text);
    }
    public bool Changed(string text,long now)
    {
        var hash=Fingerprint(text);
        var value=text.Trim();
        if(hash!=baseline)
        {
            if(saved!=null && saved.Key!=hash)Discard();
            if(preview is {Final:null} p && text.Length>p.Length && text.Length<=8000 &&
               Fingerprint(text[..p.Length])==baseline && now-lastStart<=PreviewLifetime)
            {
                p.Length=text.Length;
                baseline=hash;changedAt=now;
                State="正在预判";
                return false;
            }
            if(preview==null && pending!=null && value.Length<=8000 && SameBody(text))
            {
                baseline=hash;changedAt=now;
                return false;
            }
            // Refund the first cancelled speculation once. Further edits stay
            // under the normal cooldown, including during a long dictation.
            if(earlyPending)finishing=true;
            if(pending!=null)submitted=null;
            Cancel();
            dirty=baseline!=null;
            baseline=hash;changedAt=now;
            if(value.Length==0){dismissed=null;earlyUsed=finishing=false;}
            if(dirty && thread?.provider=="Codex" && CodexContext && value.Length>0 &&
               now-lastWarm>=RefreshMs && warming?.IsCompleted!=false)Warm(thread);
            Detail=Early?"在句末或短暂停顿时可提前复核，可能多用平台额度。托盘可关闭。":
                thread!=null && Include(thread)?"停笔后会把当前对话的可用前文和草稿交给同平台模型。托盘可关闭。":null;
            State=string.IsNullOrWhiteSpace(text) || !dirty?"实时建议":"正在输入";
        }
        if(!dirty || pending!=null)return false;
        if(value.Length==0){State="实时建议";return false;}
        if(value.Length<8){State="继续写";return false;}
        if(value.Length>8000 || value.StartsWith("/") || value.StartsWith("!")){
            State="手动建议";Detail=value.Length>8000?"草稿超过 8000 字。":"命令不触发自动复核。";return false;
        }
        if(hash==submitted && now-lastStart<60000){State="已看过";return false;}
        var wait=NormalWait(value);
        if(HasOpinion)wait=EarlyPauseMs;
        else if(CanPreview(text))wait=0;
        else if(Early && !earlyUsed && value.Length>=EarlyLength)
            wait=wait==PauseMs?0:EarlyPauseMs;
        if(now-changedAt<wait){State="停笔后看";return false;}
        if(!finishing && now-lastStart<CooldownMs){State="稍后更新";return false;}
        return true;
    }
    public void Observe(Anchor current)
    {
        Expire();
        if(thread==null || current.Text==null || !IsHere(current))return;
        var now=Environment.TickCount64;
        if(WatchEnabled && thread.provider=="Codex"){
            if(current.Text==""){
                if(baseline!=null && baseline!=Fingerprint(""))ForgetAnswer();
                if(watching==null && now>=nextCheck){
                    nextCheck=now+1050;
                    _=Watch(current,thread,watching=new CancellationTokenSource());
                }
            }else{
                StopWatching();
                if(opinion!=null && !HasOpinion)ForgetAnswer();
            }
        }
        if(!Changed(current.Text,now)){TryCommit(current.Text,now);return;}
        var request=pending=new CancellationTokenSource();
        if(Early)activeBody=Fingerprint(current.Text.TrimEnd());
        State="正在核对";
        _=Review(current,thread,request);
    }
    async Task<Anchor?> Confirm(Anchor sample)
    {
        var latest=await Task.Run(()=>NativeBox.Inspect(sample.Window,true,true,true,sample));
        return latest?.Text!=null && NativeBox.GetForegroundWindow()==sample.Window ? latest:null;
    }
    bool Current(Anchor? latest,Anchor sample,CancellationTokenSource request)
    {
        if(request.IsCancellationRequested || pending!=request)return false;
        if(latest?.Text==null || !IsHere(latest)){Reset();return false;}
        if(latest.Text==sample.Text && baseline==Fingerprint(latest.Text))return true;
        // The UI can change between polling ticks. Enqueue the actual new
        // revision rather than treating it as the next field's initial text.
        Observe(latest);
        return request==pending && SameBody(latest.Text);
    }
    async Task Review(Anchor sample,ThreadRef item,CancellationTokenSource request)
    {
        try
        {
            var ct=request.Token;
            var model=item.model??await MainWindow.Python<string>("context.py",new[]{"model",item.provider,item.id},null,ct);
            var preference=item.ReadPreference();
            ct.ThrowIfCancellationRequested();
            var confirmed=await Confirm(sample);
            // During continuous typing an additional character may arrive while
            // UI Automation confirms focus. Use only that verified newer snapshot.
            if(confirmed?.Text!=null && pending==request && !ct.IsCancellationRequested &&
               IsHere(confirmed) && confirmed.Text.StartsWith(sample.Text!,StringComparison.Ordinal) &&
               confirmed.Text.Length>sample.Text!.Length && CanPreview(confirmed.Text) &&
               baseline==Fingerprint(sample.Text)){
                changedAt=Environment.TickCount64;
                baseline=Fingerprint(confirmed.Text);
            }else if(!Current(confirmed,sample,request))return;
            sample=confirmed!;
            var basis=HasOpinion?opinion:null;
            var source=basis!=null?answerId:null;
            var stage=CanPreview(sample.Text!)?
                new Preview{Length=sample.Text!.Length,InitialLength=sample.Text.Length}:null;
            preview=stage;
            earlyPending=stage!=null || Early && !earlyUsed && sample.Text!.Trim().Length>=EarlyLength &&
                         Environment.TickCount64-changedAt<NormalWait(sample.Text.Trim());
            earlyUsed|=earlyPending;
            finishing=false;
            lastStart=Environment.TickCount64;submitted=baseline;dirty=false;
            var started=lastStart;
            State=stage!=null?"正在预判":"正在看";
            Detail=stage!=null?"边写边判断，停笔时按最新全文修正。":model+" 正在复核，继续编辑会取消旧结果。";
            var data=new { item.provider,item.id,model,history=Array.Empty<Line>(),preference,
                           draft=sample.Text,learned=ratings?.Preferred,live=true,page=sample.Page,withContext=Include(item),preview=stage!=null,
                           answerId=source,basis=basis==null?null:new {basis.decision,basis.goal,basis.why,basis.change,basis.draft} };
            if(basis!=null)ForgetAnswer();
            var result=item.provider=="Codex"?await client.Review(data,ct,n=>{if(stage!=null)stage.Number=n;}):
                await MainWindow.Python<Advice>("review.py",Array.Empty<string>(),data,ct);
            var returned=Environment.TickCount64;
            if(pending!=request || ct.IsCancellationRequested)return;
            if(stage!=null){
                if(stage.Final==null){
                    State="暂未建议";Detail=result.error??"初判过期。";
                    dirty=baseline!=submitted;
                    return;
                }
                sample=sample with {Text=stage.Final};
            }
            Anchor? fresh;
            do{
                var left=changedAt+NormalWait(sample.Text!.Trim())-Environment.TickCount64;
                if(left>0)await Task.Delay((int)left,ct);
                fresh=await Confirm(sample);
                if(!Current(fresh,sample,request))return;
            }while(Environment.TickCount64-changedAt<NormalWait(fresh!.Text!.Trim()));
            if(result.error!=null){State="暂未建议";Detail=result.error;return;}
            var elapsed=(Environment.TickCount64-changedAt)/1000.0;
            var delta=(started-changedAt)/1000.0;
            var timing=delta<0?$"提前 {-delta:F1} 秒开始":$"启动等待 {delta:F1} 秒";
            if(!string.IsNullOrEmpty(result.timing))timing+="\n"+result.timing;
            State="原话就好"; Detail=$"停笔后约 {elapsed:F1} 秒 · {timing}";
            result=result with {timing=timing,observedAt=changedAt,receivedAt=returned,readyAt=Environment.TickCount64};
            if(result.decision!="keep" && result.draft.Trim()!=fresh.Text!.Trim())
                Publish(fresh,model,result);
            earlyUsed=false;
        }
        catch(Exception){
            if(pending==request){State="暂未建议";Detail="本次未取得结果。Ctrl Alt J 可手动复核。";dirty=false;}
        }
        finally{
            if(pending==request){pending=null;preview=null;activeBody=null;earlyPending=false;}
            request.Dispose();
        }
    }
}
