using System;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace SecondLook;

// A preview belongs to one append-only edit. A focus change discards it.
internal sealed partial class LiveFlow
{
    internal const int PauseMs=550;
    const int CooldownMs=3500;
    const int EarlyPauseMs=320;
    const int EarlyLength=18;
    const int RefreshMs=5000;
    readonly CodexClient client=new();
    readonly AgyClient agy=new();
    internal UsageRhythm? Rhythm {get;set;}
    internal void RhythmDocked(){
        if(Rhythm?.Enabled==true && !Waiting && saved?.Answer!=null && HasOpinion)
            RhythmVisible(saved);
    }
    static long WallMs=>DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
    internal void RhythmVisible(Result? result,bool expanded=false){
        if(result?.Answer==null || result.Answer!=answerId || !ReferenceEquals(result,saved) ||
           result.Thread!=thread || result.Thread.provider!="Codex" || !CanWatch(thread))return;
        Rhythm?.Display(WallMs,expanded);
    }
    // Typing can beat the next 1050 ms completion poll. Check only the existing
    // local metadata operation. No draft or timing record enters a review.
    async Task FinishFast(UsageRhythm meter,ThreadRef item,long input,int epoch){
        try{
            using var limit=new CancellationTokenSource(2200);
            var (id,when)=await client.Completion(item,limit.Token);
            if(meter.Epoch!=epoch || thread!=item || !CanWatch(item))return;
            if(id!=null)meter.Completion(when,input);
        }catch{ /* Incomplete metadata is not a sample. */ }
        finally{
            if(meter.Epoch==epoch)meter.Input(input);
        }
    }
    int resolving=-1;
    void RhythmObserve(bool empty){
        if(Rhythm is not {Enabled:true} meter || thread?.provider!="Codex" || !CanWatch(thread))return;
        var now=WallMs;
        if(empty){
            if(meter.Epoch==resolving)meter.Reset();
            meter.Empty(now);
        }else if(meter.NeedsCompletion){
            if(meter.Epoch==resolving)return;
            if(thread.model==null || !client.Running){meter.Reset();return;}
            resolving=meter.Epoch;
            _=FinishFast(meter,thread,now,resolving);
        }else meter.Input(now);
    }
    public bool CodexContext {get;set;}=true;
    public bool EarlyReview {get;set;}=true;
    public bool SkipDraft {get;set;}
    public bool ReduceDrafts {get;set;}=true;
    bool MayReduce(ThreadRef item)=>ReduceDrafts && !SkipDraft && CanWatch(item) && ratings?.Learning==true;
    string? unreadReceipt;
    int trials,trialCovered,trialGaps,trialUnknown;
    void ShowTrial(){
        State="本轮答后";
        Detail="前两次同类验收讨论中，主 AI 自己补齐了关键点。本轮没请求草稿复核，仍检查答复。需要现在看，可手动复核。";
    }
    public bool AfterAnswer {get;set;}=true;
    public bool WatchEnabled=>AfterAnswer && (CodexContext || AgyContext);
    bool CanWatch(ThreadRef? item)=>AfterAnswer && item!=null && Include(item);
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
        internal RunTrace? Trace {get;init;}
        public bool Counted {get;set;}
        public bool Opened {get;set;}
    }
    Result? saved;
    void Discard()
    {
        saved?.Trace?.Retire();
        saved=null;
        if(State is "有条建议" or "有个追问" or "可补一句" or "另一路" or "答后再看" or "还有缺口" or "核对一下"){State="实时建议";Detail=null;}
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
            t.provider=="AGY"?await agy.ContextTag(t,card.Model,timeout.Token):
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
               (result.Answer==null || result.Answer==(found.provider=="Codex"
                   ?await client.Latest(found,CancellationToken.None)
                   :await agy.Latest(found,result.Model,CancellationToken.None))))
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
           d.Angle!=(a.angle??a.decision) || a.decision is "challenge" or "probe")return false;
        return d.Draft==ContentKey(a.draft) ||
            (d.Why==ContentKey(a.why) && d.Change==ContentKey(a.change));
    }
    void Publish(Anchor box,string model,Advice advice,RunTrace? trace)
    {
        if(thread==null || box.Text==null || !IsHere(box))return;
        bool insight=box.Text.Length==0;
        nextValidation=Environment.TickCount64+3000;
        saved?.Trace?.Retire();
        saved=new Result(thread,Fingerprint(box.Text),model,advice,
            insight?expires:Environment.TickCount64+180000,insight?answerId:null){Trace=trace};
        if(advice.Standby && CanWatch(thread)){
            trace?.Mark(Step.侧栏);
            unreadReceipt=advice.receipt;
            waitingForAnswer++;
            State="答后再看";
            Detail=advice.why+"\n可先发原话。若仍在本对话且输入框为空，答后复核会检查这一点。";
            return;
        }
        State=advice.Optional?"另一路":insight?"有个追问":advice.decision=="probe"?"核对一下":"有条建议";
        Detail=advice.Optional?advice.why+"\n点开看另一种做法，不会再次请求模型。":"点击查看，3 分钟内可重新打开。不会再次请求模型。";
        if(advice.Optional){trace?.Mark(Step.侧栏);options++;return;}
        available++;
        if(insight && advice.outcome=="gap"){
            State="还有缺口";
            Detail="原先的核查点仍在。"+advice.why;
            if(advice.receipt is {} receipt && readChecks.Remove(receipt)){
                trace?.Mark(Step.拦下重复);
                alreadyRead++;
                return;
            }
        }
        if(!insight && Repeated(advice)){trace?.Mark(Step.拦下重复);return;}
        trace?.Mark(Step.待展示);
        Ready?.Invoke(box,model,advice);
    }
    readonly System.Collections.Generic.HashSet<string> readChecks=new();
    int waitingForAnswer,covered,gaps,uncertain,alreadyRead;
    void CountCheck(Advice result)
    {
        if(result.receipt==null)return;
        if(result.receipt.StartsWith("trial-",StringComparison.Ordinal)){
            if(result.outcome=="covered")trialCovered++;
            else if(result.outcome=="gap")trialGaps++;
            else trialUnknown++;
            return;
        }
        switch(result.outcome){
            case "covered":covered++;break;
            case "gap":gaps++;break;
            case "uncertain":uncertain++;break;
        }
        if(result.outcome!="gap")readChecks.Remove(result.receipt);
    }
    int requests,answerRequests,complete,calls,reused,filtered,quiet,options,available,opened;
    void Count(Advice result)
    {
        if(result.error!=null)return;
        complete++;
        calls+=Math.Max(0,result.turns);
        if(result.routeReason=="deferred"){trials++;return;}
        if(result.turns==0)reused++;
        if(result.decision!="keep")return;
        if(result.routeReason is "unverified" or "locked" or "duplicate" or "filtered")filtered++;
        else quiet++;
    }
    internal void Opened(Result result){
        if(result.Opened)return;
        opened++;result.Opened=true;
        if(result.Card.Standby && result.Card.receipt is {} receipt){
            if(unreadReceipt==receipt)unreadReceipt=null;
            if(readChecks.Count>=64)readChecks.Clear();
            readChecks.Add(receipt);
        }
    }
    internal string Summary=>
        PulseSummary+
        $"实时复核 {requests} 次（草稿 {requests-answerRequests}，答后 {answerRequests}），收到有效结果 {complete} 次。\n"+
        $"可选思路 {options} 条，常规与核查 {available} 条，打开过 {opened} 张卡。\n"+
        $"无需提醒 {quiet} 次，答后拦下 {filtered} 次，原稿复用 {reused} 次。\n\n"+
        $"留在侧边的核查 {waitingForAnswer} 次。原文送出后，复核判定已覆盖 {covered} 次、仍有缺口 {gaps} 次、证据不足 {uncertain} 次。\n"+
        $"其中 {alreadyRead} 次已打开，未再次自动展开。改写、未送出或未取得答后结果不计入判定。\n\n"+
        $"自动减量 {trials} 次（草稿未调用模型）。对应答复已覆盖 {trialCovered} 次、有缺口 {trialGaps} 次、证据不足 {trialUnknown} 次。\n\n"+
        $"有效回执中的模型轮次 {calls}。取消、失败及手动请求不在此数内，不能据此核算额度。\n"+
        "仅本次运行计数，不记录正文。";
    // A verified append or undo is the user's decision, not a new request.
    internal void Adopted(Anchor box)
    {
        if(thread==null || box.Text==null || !IsHere(box))return;
        DropPulse();
        Rhythm?.Reset();
        Cancel(StopReason.补入或撤回);Discard();ForgetAnswer(StopReason.补入或撤回);
        unreadReceipt=null;
        baseline=Fingerprint(box.Text);
        dirty=earlyUsed=finishing=false;
        submitted=null;
        State="实时建议";Detail=null;
    }
    public void StopCurrent()
    {
        DropPulse();
        if(!Waiting)return;
        Rhythm?.Reset();
        StopWatching(StopReason.主动停止);Cancel(StopReason.主动停止);dirty=false;earlyUsed=finishing=false;
        State="已停止";Detail="已停止等待。继续编辑可再次复核，已提交的请求可能计入用量。";
    }
    public string? Detail {get;private set;}
    public event Action<Anchor,string,Advice>? Ready;
    public bool Eligible=>thread!=null;
    public Anchor? Expected=>thread==null?null:this.field;
    public bool IsHere(Anchor b)=>field!=null && field.Window==b.Window && field.Key==b.Key &&
        field.Page==b.Page && field.Platform==b.Platform;

    public void Reset(bool stopClient=false)=>ResetFor(stopClient?StopReason.设置变化:StopReason.重置,stopClient);
    internal void ResetFor(StopReason reason,bool stopClient=false)
    {
        DropPulse();
        Rhythm?.Reset();
        Discard();ForgetAnswer(reason);
        Cancel(reason);
        if(stopClient){client.Stop();agy.Stop();}
        unreadReceipt=null;
        dismissed=null;ratings=null;field=null;thread=null;baseline=null;dirty=false;
        earlyUsed=finishing=false;
        if(stopClient)warming=null;
        Detail=null;State="实时建议";nextLookup=0;
    }
    RunTrace? draftTrace,answerTrace;
    int priorLength;
    void Cancel(StopReason reason)
    {
        draftTrace?.Cancel(reason);draftTrace=null;
        var old=pending;pending=null;preview=null;activeBody=null;earlyPending=false;old?.Cancel();
    }
    void Warm(ThreadRef item)
    {
        if(SkipDraft)return;
        lastWarm=Environment.TickCount64;
        if(item.provider=="Codex")warming=client.Prepare(item,CodexContext);
        else if(item.provider=="AGY" && item.model!=null)warming=agy.Prepare(item,item.model,AgyContext);
    }
    sealed record BindingResult(string reason,ThreadRef? thread);
    RunTrace? bindingIssue;
    string? bindingKey;
    bool? wasBound;
    Step lastIssue;
    long lastUnbound,lastPolicy=-60000;
    void Unbound(Anchor anchor,Step reason){
        State="手动建议";
        Detail=reason switch{
            Step.标题缺失=>"未读到当前标题，请展开侧栏。",
            Step.标题重复=>"存在同名会话，已暂停自动匹配，避免用错前文。",
            Step.目录限制=>"当前目录未获本机复核授权，或路径不受支持。",
            Step.索引不可用=>"本机会话索引不可用，将自动重试。",
            Step.索引无匹配=>"本机索引中暂时没有这个标题，将自动重试。",
            Step.模型不可用=>"对话模型不可用，未切换模型。",
            Step.会话被排除=>"当前条目已归档或属于子会话。",
            Step.平台已关闭=>"本机未开启该平台。",
            _=>"会话不在近期可用列表，或本地历史不可用。"
        };
        long now=Environment.TickCount64;
        string key=Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(anchor.Platform+"\n"+anchor.Page)));
        if(wasBound==false && key==bindingKey && lastIssue==reason && now-lastUnbound<60000)return;
        wasBound=false;bindingKey=key;lastIssue=reason;lastUnbound=now;
        bindingIssue=ReviewLedger.Start(Track.绑定,anchor.Platform);
        bindingIssue?.Mark(Step.未绑定);bindingIssue?.Mark(reason);
    }
    void Bound(Anchor anchor){
        if(wasBound==true)return;
        if(bindingKey==Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(anchor.Platform+"\n"+anchor.Page))))
            bindingIssue?.Mark(Step.绑定恢复);
        ReviewLedger.Start(Track.绑定,anchor.Platform)?.Mark(Step.已绑定);
        wasBound=true;bindingKey=null;bindingIssue=null;
    }
    public async Task Bind(Anchor anchor)
    {
        if(!IsHere(anchor))ResetFor(StopReason.绑定变化);
        else if(Environment.TickCount64<nextLookup)return;
        var bound=field=anchor with {Text=null};
        nextLookup=Environment.TickCount64+15000;
        if(string.IsNullOrWhiteSpace(anchor.Page)){
            Unbound(anchor,Step.标题缺失);return;
        }
        ThreadRef? match=null;
        Step reason=Step.索引不可用;
        try{
            using var limit=new CancellationTokenSource(14000);
            var lookup=await MainWindow.Python<BindingResult>("context.py",new[]{"bind",anchor.Platform},anchor.Page,limit.Token);
            if(lookup.reason=="ok" && lookup.thread is {} found && found.provider==anchor.Platform && found.title==anchor.Page)
                match=found;
            reason=lookup.reason switch{
                "missing"=>Step.索引无匹配,"duplicate"=>Step.标题重复,"workspace"=>Step.目录限制,
                "model"=>Step.模型不可用,"excluded"=>Step.会话被排除,"disabled"=>Step.平台已关闭,
                "unavailable"=>Step.历史不可用,_=>Step.索引不可用
            };
        }catch{ /* An unreadable index must invalidate the old binding too. */ }
        if(!ReferenceEquals(bound,field))return;
        if(match!=thread){
            DropPulse();
            Rhythm?.Reset();
            Discard();ForgetAnswer(StopReason.绑定变化);
            unreadReceipt=null;
            Cancel(StopReason.绑定变化);dismissed=null;baseline=null;dirty=false;thread=match;
            ratings=match?.profileKey is {Length:64} key?new RatingProfile(key):null;Detail=null;
            earlyUsed=finishing=false;
            if(match?.provider=="Codex"){
                // Let navigation settle before spending quota on an already
                // completed answer. New completions in a bound chat poll normally.
                nextCheck=Environment.TickCount64+1350;
                Warm(match);
            }else if(match?.provider=="AGY"){
                nextCheck=Environment.TickCount64+1350;
                if(match.model!=null)Warm(match);
            }
        }
        if(thread==null)Unbound(anchor,reason);
        else{
            if(State=="手动建议"){State="实时建议";Detail=null;}
            Bound(anchor);
        }
    }
    void StopWatching(StopReason reason)
    {
        if(watching?.IsCancellationRequested!=true)answerTrace?.Cancel(reason);
        else answerTrace?.Finish(true,true);
        answerTrace=null;
        checkingAnswer=false;
        var old=watching;watching=null;old?.Cancel();
    }
    void ForgetAnswer(StopReason reason=StopReason.重置)
    {
        StopWatching(reason);
        nextCheck=0;
        if(saved?.Answer!=null)Discard();
        answerId=null;
        if(opinion!=null){opinion=null;Expired?.Invoke();}
    }
    // Normal review still waits for completion. The separate opt-in idea
    // verifies a new sent message and an empty foreground composer first.
    async Task Watch(Anchor box,ThreadRef item,CancellationTokenSource watcher)
    {
        RunTrace? trace=null;
        try{
            var ct=watcher.Token;
            var model=item.model??await MainWindow.Python<string>("context.py",new[]{"model",item.provider,item.id},null,ct);
            var meter=item.provider=="Codex" && Rhythm?.Enabled==true?Rhythm:null;
            int? epoch=meter?.Epoch;
            string? id;
            long? completion=null;
            PulseCandidate? candidate=null;
            bool scan=PulseEnabled && item.provider=="Codex";
            if(scan)(id,completion,candidate)=await client.Probe(item,model,meter!=null,ct);
            else if(meter!=null)(id,completion)=await client.Completion(item,ct);
            else id=item.provider=="Codex"?await client.Latest(item,ct):await agy.Latest(item,model,ct);
            if(ct.IsCancellationRequested || watching!=watcher)return;
            if(item!=thread || NativeBox.GetForegroundWindow()!=box.Window){DropPulse();return;}
            if(meter!=null && meter.Epoch==epoch){
                if(id==null)meter.InvalidateCompletion();
                else meter.Completion(completion,WallMs);
            }
            if(scan && PulseEnabled)TrackPulse(candidate,box,item,model);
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
            if(meter!=null && meter.Epoch==epoch)meter.Checking();
            watcher.CancelAfter(item.provider=="Codex"?35000:145000);
            var data=new {item.provider,item.id,model,history=Array.Empty<Line>(),preference,
                          draft="",adaptive=MayReduce(item),unread=unreadReceipt,learned=ratings?.Preferred,practice=OutcomePractice.Enabled(item.profileKey),live=true,page=box.Page,withContext=true,after=true,answerId=id};
            trace=answerTrace=ReviewLedger.Start(Track.答后,item.provider);
            trace?.Mark(Step.请求);
            requests++;answerRequests++;
            var result=item.provider=="Codex"?await client.Review(data,ct):await agy.Review(data,ct);
            Count(result);
            if(ct.IsCancellationRequested)return;
            trace?.Mark(Step.客户端返回);
            if(result.error!=null){trace?.Decision(result,null,item.id);return;}
            trace?.Mark(Step.校验开始);
            empty=await Task.Run(()=>NativeBox.Empty(box.Window,box),ct);
            if(empty==null || !IsHere(empty) || watching!=watcher || item!=thread ||
               NativeBox.GetForegroundWindow()!=box.Window || ct.IsCancellationRequested)return;
            trace?.Mark(Step.校验通过);
            if(unreadReceipt==result.receipt)unreadReceipt=null;
            trace?.Decision(result,null,item.id);
            CountCheck(result);
            if(result.outcome!=null && result.receipt==null)ratings?.Observe(result.priorAngle,result.outcome);
            if(meter!=null && meter.Epoch==epoch)meter.Reviewed(result.decision!="keep");
            if(result.decision=="keep")return;
            answerId=id;
            expires=Environment.TickCount64+180000;
            opinion=result with {observedAt=lastOpinion,readyAt=Environment.TickCount64};
            Publish(empty,model,opinion,trace);
        }catch(Exception ex){
            if(!watcher.IsCancellationRequested){
                if(trace!=null)trace.Mark(ex is TimeoutException?Step.回执超时:Step.失败);
                else ReviewLedger.Current?.Issue(item.provider,Step.答后探测异常);
            }
            if(watching==watcher){
                DropPulse();
                if(opinion!=null)ForgetAnswer();
            }
        }finally{
            trace?.Finish(watcher.IsCancellationRequested,watching==watcher && watcher.IsCancellationRequested);
            if(watching==watcher){answerTrace=null;watching=null;checkingAnswer=false;}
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
            Cancel(StopReason.预判过期);dirty=true;submitted=null;return;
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
        int previous=priorLength;priorLength=text.Length;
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
            var appended=draftTrace!=null && previous>0 && text.Length>previous && Fingerprint(text[..previous])==baseline;
            Cancel(value.Length==0?StopReason.输入框清空:appended?StopReason.追加输入:StopReason.文本变化);
            dirty=baseline!=null;
            baseline=hash;changedAt=now;
            if(value.Length==0){dirty=false;dismissed=null;earlyUsed=finishing=false;}
            if(dirty && thread?.provider=="Codex" && CodexContext && value.Length>0 &&
               now-lastWarm>=RefreshMs && warming?.IsCompleted!=false)Warm(thread);
            Detail=Early?"在句末或短暂停顿时可提前复核，可能多用平台额度。托盘可关闭。":
                thread!=null && Include(thread)?"停笔后会把当前对话的可用前文和草稿交给同平台模型。托盘可关闭。":null;
            State=string.IsNullOrWhiteSpace(text) || !dirty?"实时建议":"正在输入";
        }
        if(!dirty || pending!=null)return false;
        if(value.Length==0)return false;
        if(value.Length<8){State="继续写";return false;}
        if(value.Length>8000 || value.StartsWith("/") || value.StartsWith("!")){
            if(now-lastPolicy>=60000){
                lastPolicy=now;
                ReviewLedger.Start(Track.草稿,thread?.provider??"")?.Mark(value.Length>8000?Step.超长跳过:Step.命令跳过);
            }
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
        if(current.Text!="" || !CanWatch(thread))DropPulse();
        RhythmObserve(current.Text.Length==0);
        if(SkipDraft && (current.Text.Length!=0 || !CanWatch(thread))){
            // Never enter preview, warm-up or draft dispatch in this mode.
            if(watching!=null || opinion!=null)ForgetAnswer(current.Text.Length>0?StopReason.开始输入:StopReason.设置变化);
            State=CanWatch(thread)?"只看答复":"按需思考";
            Detail=CanWatch(thread)?"草稿不自动复核。答后回到当前对话并保持空框时再检查。":"草稿已跳过。答后复核需要同时启用答后建议和当前平台前文。";
            return;
        }
        if(SkipDraft && State=="只看答复"){State="实时建议";Detail=null;}
        if(CanWatch(thread)){
            if(current.Text==""){
                if(baseline!=null && baseline!=Fingerprint(""))ForgetAnswer();
                if(watching==null && now>=nextCheck){
                    nextCheck=now+(pulseJob!=null || pulseText!=null?400:1050);
                    _=Watch(current,thread,watching=new CancellationTokenSource());
                }
            }else{
                StopWatching(StopReason.开始输入);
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
        if(latest?.Text==null || !IsHere(latest)){ResetFor(StopReason.输入源失效);return false;}
        if(latest.Text==sample.Text && baseline==Fingerprint(latest.Text))return true;
        // The UI can change between polling ticks. Enqueue the actual new
        // revision rather than treating it as the next field's initial text.
        Observe(latest);
        return request==pending && SameBody(latest.Text);
    }
    async Task Review(Anchor sample,ThreadRef item,CancellationTokenSource request)
    {
        var trace=draftTrace=ReviewLedger.Start(Track.草稿,item.provider);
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
                priorLength=confirmed.Text.Length;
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
                           draft=sample.Text,watch=CanWatch(item),adaptive=MayReduce(item),learned=ratings?.Preferred,practice=OutcomePractice.Enabled(item.profileKey),live=true,page=sample.Page,withContext=Include(item),preview=stage!=null,
                           answerId=source,basis=basis==null?null:new {basis.decision,basis.goal,basis.why,basis.change,basis.draft} };
            if(stage!=null)trace?.Mark(Step.预判);
            trace?.Mark(Step.请求);
            if(basis!=null)ForgetAnswer();
            requests++;
            var result=item.provider=="Codex"?await client.Review(data,ct,n=>{if(stage!=null)stage.Number=n;}):
                item.provider=="AGY"?await agy.Review(data,ct):
                await MainWindow.Python<Advice>("review.py",Array.Empty<string>(),data,ct);
            var returned=Environment.TickCount64;
            Count(result);
            if(pending!=request || ct.IsCancellationRequested)return;
            trace?.Mark(Step.客户端返回);
            if(stage!=null){
                if(stage.Final==null){
                    if(result.error==null)trace?.Mark(Step.失效);else trace?.Failure(result.error);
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
                trace?.Mark(Step.校验开始);
                fresh=await Confirm(sample);
                if(!Current(fresh,sample,request))return;
            }while(Environment.TickCount64-changedAt<NormalWait(fresh!.Text!.Trim()));
            trace?.Mark(Step.校验通过);
            trace?.Decision(result,fresh!.Text,item.id);
            if(result.error!=null){State="暂未建议";Detail=result.error;return;}
            var elapsed=(Environment.TickCount64-changedAt)/1000.0;
            var delta=(started-changedAt)/1000.0;
            var timing=delta<0?$"提前 {-delta:F1} 秒开始":$"启动等待 {delta:F1} 秒";
            if(!string.IsNullOrEmpty(result.timing))timing+="\n"+result.timing;
            if(result.routeReason=="deferred"){ShowTrial();earlyUsed=false;return;}
            State="原话就好"; Detail=$"停笔后约 {elapsed:F1} 秒 · {timing}";
            result=result with {timing=timing,observedAt=changedAt,receivedAt=returned,readyAt=Environment.TickCount64};
            if(result.decision!="keep" && result.draft.Trim()!=fresh.Text!.Trim())
                Publish(fresh,model,result,trace);
            earlyUsed=false;
        }
        catch(Exception ex){
            if(!request.IsCancellationRequested)trace?.Mark(ex is TimeoutException?Step.回执超时:Step.失败);
            if(pending==request){State="暂未建议";Detail="本次未取得结果。Ctrl Alt J 可手动复核。";dirty=false;}
        }
        finally{
            trace?.Finish(request.IsCancellationRequested);
            if(pending==request){draftTrace=null;pending=null;preview=null;activeBody=null;earlyPending=false;}
            request.Dispose();
        }
    }
}
