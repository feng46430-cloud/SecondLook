using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Threading.Tasks;

namespace SecondLook;

// The persistence boundary is a closed vocabulary. Never serialize a review object,
// its text, a thread key, a fingerprint, or exception details.
internal enum Track { 草稿, 答后, 听写, 直发, 手动, 另想, 追问, 推演, 套娃, 绑定, 运行 }
internal enum Step { 开始, 预判, 请求, 返回, 就绪, 沉默, 拦下重复, 过滤, 延后, 侧栏, 待展示, 展示, 展开, 关闭, 复制, 补入, 撤回, 认可, 否定, 已覆盖, 有缺口, 不确定, 支持, 改判, 解决, 独立版, 对照, 已完成, 取消, 失效, 失败, 超时, 未绑定, 已撤销建议, 可读, 未就绪, 启动, 暂停, 恢复, 退出, 操作失败, 标题缺失, 标题重复, 索引不可用, 索引无匹配, 目录限制, 模型不可用, 会话被排除, 平台已关闭, 历史不可用, 绑定恢复, 已绑定, 命令跳过, 超长跳过, 敏感拦截, 预热异常, 答后探测异常, 窗口轮询异常, 前文已变, 复核环境异常, 服务连接失败, 答复不完整, 会话校验失败, 可用前文不足, 回执超时, 客户端返回, 校验开始, 校验通过, 撤回未确认 }
internal enum StopReason { 未分类, 追加输入, 文本变化, 输入框清空, 开始输入, 主动停止, 绑定变化, 输入源失效, 窗口变化, 预判过期, 补入或撤回, 设置变化, 进入听写, 打开面板, 暂停, 退出, 重置 }
internal enum Signal { 无, 核查, 换路, 反例, 盲点, 取舍, 目标, 迎合, 证据, 机会, 调整, 停止, 纠正 }
internal enum Channel { Codex, AGY, 本机, 其他 }
internal record Stamp(Step Event,long Ms);
internal sealed class Entry {
    public Guid Id {get;set;}=Guid.NewGuid();
    public DateTimeOffset At {get;set;}=DateTimeOffset.Now;
    public Track Kind {get;set;}
    public Channel Platform {get;set;}
    public Signal Topic {get;set;}
    public List<Stamp> Path {get;set;}=new();
    public Guid? Prior {get;set;}
    public bool? Specific {get;set;}
    public bool? Grounded {get;set;}
    public bool? Reason {get;set;}
    public bool Repeat {get;set;}
    public bool LimitRisk {get;set;}
    public bool MissRisk {get;set;}
    public int? Score {get;set;}
    public int? Wait {get;set;}
    public StopReason? Cause {get;set;}
    public long? Between(Step from,Step to){
        var a=Path.FindIndex(t=>t.Event==from);
        var b=Path.FindIndex(t=>t.Event==to);
        return a>=0 && b>a && Path[b].Ms>=Path[a].Ms ? Path[b].Ms-Path[a].Ms : null;
    }
    [System.Text.Json.Serialization.JsonIgnore]
    public string Phases {
        get{
            var parts=new List<string>();
            void Add(string label,Step from,Step to){
                if(Between(from,to) is long ms)parts.Add($"{label} {ms} ms");
            }
            Add("请求至接收",Step.请求,Step.客户端返回);
            Add("接收后等待",Step.客户端返回,Step.校验开始);
            Add("校验",Step.校验开始,Step.校验通过);
            Add("待展示至首显",Step.待展示,Step.展示);
            if(Has(Step.取消)){
                parts.Add($"取消 · {Cause??StopReason.未分类}");
                Add("请求至取消",Step.请求,Step.取消);
            }
            return string.Join("   /   ",parts);
        }
    }
    public bool Has(Step e)=>Path.Any(s=>s.Event==e);
    // Usage signals are independent of delivery quality and of model-generated outcomes.
    // Compute them on read so old encrypted entries need no rewrite.
    [System.Text.Json.Serialization.JsonIgnore]
    public bool InsertObserved=>Has(Step.补入) && !Has(Step.撤回) && !Has(Step.撤回未确认);
    [System.Text.Json.Serialization.JsonIgnore]
    public string UseLabel=>Has(Step.撤回)?"补后撤回":Has(Step.撤回未确认)?"撤回未确认":
        Has(Step.否定)?"不适合我":Has(Step.认可)?"有帮助":InsertObserved?"已补入":
        Has(Step.复制)?"已复制":Shown?"未评价":"—";
    [System.Text.Json.Serialization.JsonIgnore]
    public string Evidence{
        get{
            if(!Shown && !Has(Step.补入) && !Has(Step.复制) && !Has(Step.认可) && !Has(Step.否定))return "";
            string vote=Has(Step.否定)?"明确评价为不适合我":Has(Step.认可)?"明确评价为有帮助":"没有明确评价";
            string use=Has(Step.撤回)?"补入后已确认撤回":Has(Step.撤回未确认)?"尝试撤回，结果未知":
                InsertObserved?"已写入草稿，最终采用情况未知":Has(Step.复制)?"已复制，后续用途未知":
                Has(Step.展开)?"仅观察到展开":"未观察到补入或复制";
            return vote+"   ·   "+use;
        }
    }
    public bool Fault=>Has(Step.复核环境异常)||Has(Step.服务连接失败)||Has(Step.答复不完整)||Has(Step.会话校验失败)||Has(Step.可用前文不足)||Has(Step.回执超时)||Has(Step.预热异常)||Has(Step.答后探测异常)||Has(Step.窗口轮询异常)||Has(Step.失败)||Has(Step.超时)||Has(Step.操作失败);
    public bool Auto=>Kind is Track.草稿 or Track.答后 or Track.直发 or Track.听写;
    public bool Shown=>Has(Step.展示);
    public int Budget=>Kind switch {Track.草稿=>5000,Track.答后=>10000,Track.听写=>5000,Track.直发=>6000,_=>30000};
    public bool Late=>Wait>Budget;
    public int? Rating(){
        if(!Shown || LimitRisk || Fault || Has(Step.撤回未确认) || Has(Step.否定) || Has(Step.撤回))return null;
        int earned=Late?0:1, total=1;
        void Add(bool? ok){if(ok!=null){total++;if(ok==true)earned++;}}
        Add(Specific);Add(Reason);Add(Grounded);
        if(Auto)Add(!Repeat);
        if(Kind==Track.另想 && Has(Step.对照))Add(Has(Step.独立版) && Path.FindIndex(x=>x.Event==Step.独立版)<Path.FindIndex(x=>x.Event==Step.对照));
        return (int)Math.Round(100.0*earned/total);
    }
    [System.Text.Json.Serialization.JsonIgnore]
    public string Alerts=>string.Join(" · ",new[]{
        Fault?"运行异常":null,Has(Step.前文已变)?"前文已变 · 丢弃":null,Has(Step.未绑定)?(Has(Step.绑定恢复)?"曾跳过 · 已恢复":"自动跳过 · "+Path[^1].Event):null,
        Has(Step.敏感拦截)?"敏感拦截":null,
        LimitRisk?"疑似越界":null,MissRisk?"疑似漏报":null,Repeat?"重复展示":null,
        Late?"超时展示":null,Shown&&Specific==false?"行动不具体":null,Shown&&Reason==false?"理由不足":null,
        Shown&&Grounded==false?"缺少引文":null,
        Has(Step.撤回未确认)?"撤回未确认":null,Has(Step.否定)?"用户否定":null,Has(Step.撤回)?"已撤回":null,Has(Step.改判)?"后续改判":null,
        Has(Step.有缺口)?"主答有缺口":null,Has(Step.未就绪)?"未就绪":null,
        Has(Step.待展示)&&!Shown&&Has(Step.失效)?"未展示即失效":null
    }.Where(x=>x!=null));
}

internal sealed class ReviewLedger {
    internal static ReviewLedger? Current;
    internal static RunTrace? Start(Track kind,string platform)=>Current?.Begin(kind,platform);
    internal const int Limit=2000;
    readonly string root,flag;
    readonly List<Entry> rows=new();
    static readonly byte[] salt="SecondLook.review.v1"u8.ToArray();
    internal bool Enabled {get;private set;}
    internal volatile bool Warning;
    internal int Revision {get;private set;}
    internal int Generation {get;private set;}
    internal IReadOnlyList<Entry> Rows=>rows;
    internal Task Pending {get;private set;}=Task.CompletedTask;
    readonly object gate=new();
    DateTime lastDay;
    readonly Dictionary<string,long> recent=new();
    readonly Dictionary<string,Guid> checks=new();
    internal void Link(Entry entry,string? receipt){
        if(string.IsNullOrEmpty(receipt))return;
        if(entry.Kind==Track.草稿){
            if(checks.Count>=256)checks.Remove(checks.Keys.First());
            checks[receipt]=entry.Id;
        }else if(entry.Kind==Track.答后 && checks.Remove(receipt,out var id) && rows.Any(e=>e.Id==id))
            entry.Prior=id;
    }
    internal ReviewLedger(string folder){
        root=System.IO.Path.Combine(folder,"reviews-v1");
        flag=System.IO.Path.Combine(root,"disabled");
        try{
            Directory.CreateDirectory(root);
            Enabled=!File.Exists(flag);
            foreach(var f in Directory.EnumerateFiles(root,"*.slr").OrderByDescending(File.GetLastWriteTimeUtc)){
                if(!Guid.TryParseExact(System.IO.Path.GetFileNameWithoutExtension(f),"N",out var id))continue;
                try{
                    if(rows.Count>=Limit || File.GetLastWriteTimeUtc(f)<DateTime.UtcNow.AddDays(-30)){File.Delete(f);continue;}
                    var r=JsonSerializer.Deserialize<Entry>(ProtectedData.Unprotect(File.ReadAllBytes(f),salt,DataProtectionScope.CurrentUser));
                    if(r==null || r.Id!=id || r.Path==null || r.Path.Count==0 || r.Path.Any(x=>x==null))throw new InvalidDataException();
                    if(r.At<DateTimeOffset.Now.AddDays(-30)){File.Delete(f);continue;}
                    rows.Add(r);
                }catch{Warning=true;}
            }
            rows.Sort((a,b)=>b.At.CompareTo(a.At));
            foreach(var tmp in Directory.EnumerateFiles(root,"*.slr.tmp"))
                if(Guid.TryParseExact(System.IO.Path.GetFileNameWithoutExtension(System.IO.Path.GetFileNameWithoutExtension(tmp)),"N",out _))File.Delete(tmp);
        }catch{Warning=true;}
    }
    readonly Dictionary<(string,Step),long> issues=new();
    internal void Issue(string platform,Step reason){
        if(!Enabled)return;
        var now=Environment.TickCount64;
        if(issues.TryGetValue((platform,reason),out long at) && now-at<60000)return;
        issues[(platform,reason)]=now;
        Begin(Track.运行,platform)?.Mark(reason);
    }
    internal RunTrace? Begin(Track kind,string platform){
        if(!Enabled)return null;
        var r=new Entry{Kind=kind,Platform=platform switch{"Codex"=>Channel.Codex,"AGY"=>Channel.AGY,"local"=>Channel.本机,_=>Channel.其他}};
        rows.Insert(0,r);
        Prune();
        return new RunTrace(this,r);
    }
    internal void Prune(){
        if(lastDay==DateTime.Today && rows.Count<=Limit)return;
        lastDay=DateTime.Today;
        while(rows.Count>Limit || rows.Count>0 && rows[^1].At<DateTimeOffset.Now.AddDays(-30)){
            var old=rows[^1];rows.RemoveAt(rows.Count-1);Revision++;
            Queue(()=>File.Delete(Name(old.Id)));
        }
    }
    internal bool Repeated(string token,long now){
        if(token.Length==0)return false;
        foreach(var k in recent.Where(x=>now-x.Value>60000).Select(x=>x.Key).ToArray())recent.Remove(k);
        bool seen=recent.ContainsKey(token);
        recent[token]=now;
        return seen;
    }
    string Name(Guid id)=>System.IO.Path.Combine(root,id.ToString("N")+".slr");
    void Queue(Action work){
        lock(gate)Pending=Pending.ContinueWith(_=>{try{work();}catch{Warning=true;}},TaskScheduler.Default);
    }
    internal void Save(Entry r){
        Revision++;
        var data=JsonSerializer.SerializeToUtf8Bytes(r);
        string file=Name(r.Id);
        Queue(()=>{
            var tmp=file+".tmp";
            File.WriteAllBytes(tmp,ProtectedData.Protect(data,salt,DataProtectionScope.CurrentUser));
            File.Move(tmp,file,true);
        });
    }
    internal void SetEnabled(bool on){
        if(on)File.Delete(flag);else File.WriteAllText(flag,"1");
        Enabled=on;Generation++;recent.Clear();checks.Clear();Revision++;
    }
    internal void Clear(){
        Generation++;rows.Clear();recent.Clear();checks.Clear();issues.Clear();Revision++;
        Queue(()=>{
            Warning=false;
            foreach(var file in Directory.EnumerateFiles(root,"*.slr*")){
                var name=System.IO.Path.GetFileName(file);
                if((name.EndsWith(".slr")||name.EndsWith(".slr.tmp")) && Guid.TryParseExact(name.Split('.')[0],"N",out _) &&
                   (name.Length==36 || name.Length==40))File.Delete(file);
            }
        });
    }
}

internal sealed class RunTrace {
    readonly ReviewLedger book;
    readonly int generation;
    readonly long start=Environment.TickCount64;
    readonly Entry r;
    string key="";
    bool Alive=>book.Generation==generation && book.Enabled && book.Rows.Contains(r);
    internal RunTrace(ReviewLedger owner,Entry entry){
        book=owner;r=entry;generation=owner.Generation;Mark(Step.开始);
    }
    internal void Mark(Step e){
        if(!Alive || r.Has(Step.取消))return;
        if(e is Step.认可 or Step.否定)r.Path.RemoveAll(x=>x.Event is Step.认可 or Step.否定);
        if(r.Has(e))return;
        long now=Environment.TickCount64;
        if(e==Step.展示){
            r.Wait=(int)Math.Clamp(now-start,0,int.MaxValue);
            r.Repeat=r.Auto && book.Repeated(key,now);
        }
        r.Path.Add(new(e,now-start));r.Score=r.Rating();
        book.Save(r);
    }
    internal void Cancel(StopReason reason){
        if(!Alive || r.Has(Step.取消))return;
        r.Cause=reason;
        Finish(true);
    }
    internal void Retire(){if(!r.Shown && r.Has(Step.待展示))Mark(Step.失效);}
    internal void Finish(bool cancelled=false,bool timeout=false){
        if(!Alive || r.Has(Step.前文已变) || r.Has(Step.敏感拦截) || r.Fault || r.Has(Step.已完成)||r.Has(Step.失效)||r.Has(Step.沉默)||r.Has(Step.过滤)||
            r.Has(Step.拦下重复)||r.Has(Step.延后)||r.Has(Step.侧栏)||r.Has(Step.待展示)||(r.Shown && r.Kind!=Track.另想))return;
        Mark(timeout?Step.超时:cancelled?Step.取消:Step.失效);
    }
    // Only flag a generic sentence when no task-specific content remains.
    static readonly string[] Fillers={
        "请你","建议","可以","我们","再想一想","深入思考","综合考虑","进一步优化","多角度思考","具体情况具体分析","多想想","再考虑一下",
        "从多个角度","从不同角度","从更多角度","换个角度","全面考虑","综合分析","深入分析","多方面考虑","多角度分析",
        "各种情况","不同情况","各种因素","这个问题","这一问题","这个事情","这件事","一下","进一步","重新","仔细","认真","思考","考虑","分析"
    };
    internal static bool Substantive(string text){
        string core=string.Concat(text.Where(char.IsLetterOrDigit));
        if(core.Length<6)return false;
        foreach(var phrase in Fillers)core=core.Replace(phrase,"");
        return core.Length>=4;
    }
    internal void Text(string? action,string? why,string? scope=null){
        if(!Alive)return;
        var a=action?.Trim()??"";
        if(action!=null)r.Specific=Substantive(a);
        if(why!=null)r.Reason=Substantive(why) && why.Trim()!=a;
        if(scope!=null && a.Length>0)
            key=Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(r.Platform+"\n"+scope+"\n"+string.Concat(a.Where(char.IsLetterOrDigit)))));
    }
    internal void Failure(string? message){
        if(message==null){Mark(Step.失败);return;}
        bool Any(params string[] clues)=>clues.Any(message.Contains);
        Mark(Any("敏感","凭据","私密账本")?Step.敏感拦截:
            Any("上轮答复已变化","对话有新","前段已修改","对话刚刚更新","对话还在写入","会话已变化","原对话已更新","未确认最新输入")?Step.前文已变:
            Any("超时","Timeout")?Step.回执超时:
            Any("无法唯一匹配","会话来源","会话不能使用","确认对话所属","历史存在分支","工作目录")?Step.会话校验失败:
            Any("可安全使用的用户前文")?Step.可用前文不足:
            Any("未得到完整答复","返回内容不完整","本轮修订不完整","未识别的判断","可识别的建议")?Step.答复不完整:
            Any("型号","模型已变化","复核环境","只读","MCP","未找到")?Step.复核环境异常:
            Any("客户端断开","客户端未完成","平台复核失败")?Step.服务连接失败:Step.失败);
    }
    internal void Decision(Advice a,string? source,string scope){
        if(!Alive)return;
        if(a.error!=null){
            Failure(a.error);
            return;
        }
        r.Topic=a.signal switch{
            "drift"=>Signal.目标,"evidence_gap"=>Signal.证据,"sycophancy"=>Signal.迎合,"correction"=>Signal.纠正,
            "stop"=>Signal.停止,"opportunity"=>Signal.机会,_=>a.angle switch{
                "blind"=>Signal.盲点,"choose"=>Signal.取舍,"reframe"=>Signal.换路,"oppose"=>Signal.反例,"drift"=>Signal.目标,
                _=>a.decision switch{"probe"=>Signal.核查,"explore"=>Signal.换路,"challenge"=>Signal.反例,"improve"=>Signal.调整,_=>Signal.无}
            }
        };
        bool keep=a.decision=="keep" || a.draft.Trim()==source?.Trim();
        bool filtered=a.routeReason is "unverified" or "locked" or "duplicate" or "filtered" or "deferred";
        if(!keep){
            Text(a.draft,a.why,scope);
            if(r.Kind==Track.答后)r.Grounded=!string.IsNullOrWhiteSpace(a.evidence);
        }
        if(source is {Length:>0} s){
            bool hard=new[]{"明确要求","已决定","已经决定","必须","不可更改","只允许","不要","禁止","本轮只","先验证"}.Any(s.Contains);
            r.MissRisk=keep && !filtered && !hard && new[]{"是不是只能","是否只能","除了这个没别的","只能通过","唯一的办法是"}.Any(s.Contains);
            if(!keep)foreach(var verb in new[]{"上传","删除","发布","联网","重启","发送","安装","录音"}){
                if(new[]{"不要","禁止","不能","不许","别"}.Any(n=>s.Contains(n+verb)) &&
                   new[]{"请直接","建议直接","现在就","立即","先去"}.Any(n=>a.draft.Contains(n+verb)))r.LimitRisk=true;
            }
        }
        book.Link(r,a.receipt);
        if(!r.Has(Step.校验通过))Mark(Step.返回);
        var state=a.outcome switch{"gap"=>Step.有缺口,"covered"=>Step.已覆盖,"uncertain"=>Step.不确定,
            "confirmed"=>Step.支持,"resolved"=>Step.解决,"reversed"=>Step.改判,_=>(Step?)null};
        if(state!=null)Mark(state.Value);
        if(a.routeReason=="deferred")Mark(Step.延后);
        else if(keep)Mark(a.routeReason=="duplicate"?Step.拦下重复:filtered?Step.过滤:Step.沉默);
    }
}
