using System;
using System.Linq;
using System.Collections.Generic;
using System.Text.Json.Serialization;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;

namespace SecondLook;

public record Discussion(string answer,string draft,string? error);
public record Choice(string label,string outcome);
public record Route(string title,string start,Choice[] options);
public record Experiment(string scene,string criterion,Route a,Route b,string? error);
public record ReviewLayer(string step,string verdict,string origin,string quote,string finding,
    string action,string test,string flip,string stop,string binding,string? error);

public sealed record Perspective(string kind, string goal, string current, string finding,
    string alternative, string test, string draft, string origin, string evidence,
    string scope, string? error, string stamp)
{
    public Sketch? sketch {get;init;}
    public string mode {get;init;}="auto";
    public string angle {get;init;}="none";
    public string counter {get;init;}="";
    public string blindspot {get;init;}="";
    sealed record Identity(string model,string key);
    RatingProfile? profile;
    readonly List<Exchange> turns=new();
    sealed record Exchange(string question,string answer);
    [JsonIgnore] public string Feedback=>profile?.Summary??"本次未启用评价。";
    [JsonIgnore] public bool Learning=>profile?.Learning==true;
    public void SetLearning(bool enabled)=>profile?.SetLearning(enabled);
    public void RecordCopy()=>profile?.Observe(mode!="auto"?mode:angle,"copy");
    public void Rate(bool helpful)=>profile?.Rate(mode!="auto"?mode:angle is "reframe" or "drift" or "blind" or "choose" or "oppose"?angle:kind switch {
        "drift"=>"drift","blindspot"=>"blind","alternative" or "idea"=>"reframe",_=>"choose"},helpful);
    public void ResetRatings()=>profile?.Reset();
    public bool canCompare {get;init;}
    public string verdict {get;init;}="";
    public string comparison {get;init;}="";
    // Bind this window's result to its source. No process-wide history or disk cache.
    sealed record Request(string provider, string id, string model, string page,
        string draft, bool live, bool withContext, Line[] history, string preference,string mode,string learned);
    sealed record Verification(string? stamp);
    Request? request;
    Anchor? source;
    static Perspective Failed(string message) =>
        new("","","","","","","","","","",message,"");

    static async Task<bool> Matches(Anchor box, CancellationToken token)
    {
        var now=await Task.Run(()=>NativeBox.Inspect(box.Window,true,true,false,box),token);
        return !token.IsCancellationRequested && now!=null && now.Text==box.Text;
    }

    static bool Include(string provider) =>
        Application.Current is App app && app.IncludePerspectiveContext(provider);

    static bool Allowed(Request input) => !input.withContext || Include(input.provider);

    public static async Task<Perspective> GetAsync(Anchor box, CancellationToken token,
        ThreadRef? selected=null, Line[]? history=null, string preference="",string mode="auto")
    {
        if(box.Text==null || string.IsNullOrWhiteSpace(box.Page))
            return Failed("未能确认当前对话，请展开侧栏后再试。");
        bool direct=selected==null;
        bool include=direct && Include(box.Platform);
        if(direct)history=null;
        if(string.IsNullOrWhiteSpace(box.Text) && !include && !(history?.Length>0))
            return Failed("没有可用的前文。写点想法后就能另想。");
        var menu=await MainWindow.Python<ThreadRef[]>("context.py",new[]{"live",box.Platform},null,token);
        var matches=menu.Where(t=>t.provider==box.Platform && t.title==box.Page).ToArray();
        if(matches.Length!=1 || (selected!=null &&
            (selected.id!=matches[0].id || selected.provider!=box.Platform)))
            return Failed("未能唯一匹配当前对话。请检查侧栏和所选会话。");
        var thread=matches[0];
        var identity=await MainWindow.Python<Identity>("context.py",new[]{"identity",thread.provider,thread.id},null,token);
        var ratings=new RatingProfile(identity.key);
        if(direct)preference=thread.ReadPreference();
        var data=new Request(thread.provider,thread.id,identity.model,box.Page,box.Text,direct,
            include,history??Array.Empty<Line>(),preference,mode,ratings.Preferred);
        if(!await Matches(box,token) || !Allowed(data))
            return Failed("输入、对话或前文设置有变化，未提交。");
        var result=await MainWindow.Python<Perspective>("perspective.py",Array.Empty<string>(),data,token);
        if(!string.IsNullOrEmpty(result.error))return result;
        if(string.IsNullOrEmpty(result.stamp) || !await Bound(box,token) || !Allowed(data))
            return Failed("输入或对话已变化，旧结果已丢弃。");
        result.request=data;
        result.source=box;
        result.profile=ratings;
        return result with {mode=mode};
    }

    public async Task<Perspective> CompareAsync(Anchor box,CancellationToken token)
    {
        const string expired="对话、输入或前文设置有变化，两版结果已丢弃。";
        if(!canCompare || request==null || !await StillCurrentAsync(box,token))return Failed(expired);
        token.ThrowIfCancellationRequested();
        try{
            // The second response can explain the first version, never replace it.
            var input=new {data=request,first=this};
            var result=await MainWindow.Python<Perspective>("perspective.py",new[]{"compare"},input,token);
            if(!string.IsNullOrEmpty(result.error))return Failed(result.error);
            if(result.stamp!=stamp || !await Bound(source??box,token) || !Allowed(request))return Failed(expired);
            return result with {alternative=this.alternative, request=this.request, source=this.source, profile=this.profile, mode=this.mode, canCompare=false};
        }catch(OperationCanceledException){throw;}
        catch{
            if(!await StillCurrentAsync(box,token))return Failed(expired);
            return this with {canCompare=false,verdict="对照未完成",comparison="未收到有效的对照结果，已保留独立版。"};
        }
    }

    static async Task<bool> Bound(Anchor box,CancellationToken token) =>
        !token.IsCancellationRequested && (Application.Current is App app && app.IsParkedSource(box)
            || await Matches(box,token));

    public async Task<bool> ReattachAsync(Anchor box,CancellationToken token)
    {
        if(!await StillCurrentAsync(box,token,true))return false;
        source=box;
        return true;
    }

    public async Task<Discussion> AskAsync(Anchor box,string question,CancellationToken token)
    {
        if(question.Trim().Length is 0 or >1000)return new("","","请输入 1 到 1000 字。");
        var reply=await Extend<Discussion>(box,"ask",question,token);
        if(string.IsNullOrEmpty(reply.error) && !string.IsNullOrEmpty(reply.answer)){
            turns.Add(new(question.Trim(),reply.answer));
            if(turns.Count>3)turns.RemoveAt(0);
        }
        return reply;
    }
    public Task<Experiment> TryAsync(Anchor box,CancellationToken token)=>Extend<Experiment>(box,"trial","",token);
    internal Task<ReviewLayer> EvaluateAsync(string step,ReviewLayer? previous,CancellationToken token)
    {
        if(request==null || canCompare || !Allowed(request) || source==null ||
           step is not ("audit" or "branch" or "judge") || (step=="judge")!=(previous!=null))
            throw new InvalidOperationException();
        token.ThrowIfCancellationRequested();
        return MainWindow.Python<ReviewLayer>("perspective.py",new[]{step},
            new {data=request,card=this,previous},token);
    }
    async Task<T> Extend<T>(Anchor box,string step,string question,CancellationToken token)
    {
        // The window verifies before and after. The Python side also pins every call to the same snapshot.
        token.ThrowIfCancellationRequested();
        if(request==null || canCompare || !Allowed(request) || source==null || box.Key!=source.Key || box.Window!=source.Window || box.Page!=source.Page || box.Text!=source.Text || box.Platform!=source.Platform)throw new InvalidOperationException();
        return await MainWindow.Python<T>("perspective.py",new[]{step},
            new {data=request,card=this,turns=turns.ToArray(),question},token);
    }

    public async Task<bool> StillCurrentAsync(Anchor box,CancellationToken token,bool reattach=false,bool strict=false)
    {
        if(request==null || source==null || source.Window!=box.Window || (!reattach && source.Key!=box.Key) ||
           source.Text!=box.Text || source.Platform!=box.Platform || source.Page!=box.Page ||
           !Allowed(request))return false;
        try{
            var check=await MainWindow.Python<Verification>("perspective.py",new[]{"check"},request,token);
            return check.stamp==stamp && (reattach || strict?await Matches(box,token):await Bound(source??box,token)) && Allowed(request);
        }catch{return false;}
    }
}
