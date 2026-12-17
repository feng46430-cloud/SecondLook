using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;

namespace SecondLook;

// Accessed on the WPF dispatcher. Messages have unique ids even after a process restart.
internal sealed class CodexClient
{
    Process? host;
    int serial;
    readonly Dictionary<int,TaskCompletionSource<Reply>> pending=new();
    readonly SemaphoreSlim writer=new(1,1);
    record Reply(int num,bool prepared,string? error, JsonElement metrics,
                 string decision,string goal,string why,string change,string draft,string? answerId,string? origin,string? evidence,string? angle,string? signal,string? outcome,string? priorAngle,string? contextTag, string? mark,Sketch? sketch);
    Process GetHost()
    {
        if(host is { HasExited:false })return host;
        Stop();
        var started=host=MainWindow.StartPython("live_codex.py");
        started.ErrorDataReceived+=(_,_)=>{};
        started.BeginErrorReadLine();
        _=Receive(started);
        return started;
    }
    async Task Receive(Process process)
    {
        try
        {
            while(await process.StandardOutput.ReadLineAsync() is string line)
            {
                if(host!=process)return;
                var r=JsonSerializer.Deserialize<Reply>(line);
                if(r!=null && pending.Remove(r.num,out var target))target.TrySetResult(r);
            }
        }
        catch(Exception) { /* Stop fails every outstanding request. */ }
        finally { if(host==process)Stop(); }
    }
    async Task Write(Process process,object packet)
    {
        await writer.WaitAsync();
        try
        {
            if(host!=process)throw new OperationCanceledException();
            await process.StandardInput.WriteLineAsync(JsonSerializer.Serialize(packet));
            await process.StandardInput.FlushAsync();
        }
        finally {writer.Release();}
    }
    async Task<Reply> Send(string op, object data,CancellationToken ct,Action<int>? queued=null)
    {
        ct.ThrowIfCancellationRequested();
        var process=GetHost();
        int num=++serial;
        var source=new TaskCompletionSource<Reply>(TaskCreationOptions.RunContinuationsAsynchronously);
        pending.Add(num,source);
        try
        {
            await Write(process,new {op,num,data});
            queued?.Invoke(num);
            return await source.Task.WaitAsync(TimeSpan.FromSeconds(op=="prepare"?25:90),ct);
        }
        catch(OperationCanceledException)
        {
            if(host==process && pending.ContainsKey(num))
                try{await Write(process,new {op="cancel",num});}catch{if(host==process)Stop();}
            throw;
        }
        catch{if(host==process)Stop(); throw;}
        finally{pending.Remove(num);}
    }
    public async Task Prepare(ThreadRef t,bool withContext)
    {
        if(t.provider!="Codex" || t.model==null)return;
        try {await Send("prepare",new { t.provider,t.id,t.model,page=t.title,withContext },CancellationToken.None);}
        catch { /* A failed warm-up must not submit or retry the draft. */ }
    }
    public async Task<string?> ContextTag(ThreadRef t,CancellationToken ct)=>
        (await Send("check",new { t.provider,t.id,t.model },ct)).contextTag;
    public async Task<string?> Latest(ThreadRef t,CancellationToken ct)
    {
        var reply=await Send("latest",new { t.provider,t.id,t.model,withContext=true },ct);
        return reply.answerId;
    }
    public async Task Commit(int num,string draft)
    {
        var process=host;
        if(process==null || !pending.ContainsKey(num))return;
        try {await Write(process,new {op="commit",num,data=new {draft}});}
        catch {if(host==process)Stop();}
    }
    public async Task<Advice> Review(object data,CancellationToken ct,Action<int>? queued=null)
    {
        var r=await Send("review",data,ct,queued);
        string? detail=null;
        if(r.metrics.ValueKind==JsonValueKind.Object && r.metrics.TryGetProperty("first",out var first))
        {
            int accepted=r.metrics.TryGetProperty("accepted",out var a)?a.GetInt32():r.metrics.GetProperty("sent").GetInt32();
            int last=r.metrics.GetProperty("last").GetInt32(), total=r.metrics.GetProperty("total").GetInt32();
            int offset=0;
            if(r.metrics.TryGetProperty("mode",out var mode)){
                detail=mode.GetString();
                if(mode.GetString()!="直接采用初判" && r.metrics.TryGetProperty("commit",out var commit))offset=commit.GetInt32();
                detail+="\n";
            }
            detail+=$"准备 {(accepted-offset)/1000.0:F1} · 等首字 {(first.GetInt32()-accepted)/1000.0:F1} · 输出 {(last-first.GetInt32())/1000.0:F1} · 收尾 {(total-last)/1000.0:F1} 秒";
        }
        if(r.metrics.ValueKind==JsonValueKind.Object && r.metrics.TryGetProperty("messages",out var messages))
        {
            var label=r.metrics.GetProperty("partial").GetBoolean()?"前文节选":"前文";
            detail=(detail==null?"":detail+"\n")+$"{label} {messages.GetInt32()} 条";
            if(r.metrics.GetProperty("localHit").GetBoolean())detail+=" · 本地复用";
            if(r.metrics.TryGetProperty("tokens",out var tokens) && tokens.GetInt32()>0 &&
               r.metrics.TryGetProperty("cached",out var cached))
                detail+=$" · 服务端复用 {cached.GetInt32()}/{tokens.GetInt32()}（{cached.GetInt32()*100.0/tokens.GetInt32():F1}%）";
            if(r.metrics.TryGetProperty("affinity",out var affinity) && !affinity.GetBoolean())
                detail+=" · 独立会话";
        }
        if(!string.IsNullOrEmpty(r.origin) && !string.IsNullOrEmpty(r.evidence))
            detail=$"你的原话  {r.origin}\n上轮答复  {r.evidence}\n{detail}";
        return new Advice(r.decision,r.goal,r.why,r.change,r.draft,r.error){timing=detail,angle=r.angle,signal=r.signal,outcome=r.outcome,priorAngle=r.priorAngle,contextTag=r.contextTag,mark=r.mark,sketch=r.sketch};
    }
    public void Stop()
    {
        var process=host;
        host=null;
        foreach(var request in pending.Values)request.TrySetException(new InvalidOperationException());
        pending.Clear();
        if(process!=null)_=Reap(process);
    }
    static async Task Reap(Process process)
    {
        using(process)
        {
            try{
                process.StandardInput.Close();
                await process.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(20)).ConfigureAwait(false);
            }catch{try{process.Kill(true);}catch{}}
        }
    }
}
