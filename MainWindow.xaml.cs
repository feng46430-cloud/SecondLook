using System;
using System.IO;
using System.Globalization;
using System.Windows.Documents;
using System.Windows.Media;
using System.Diagnostics;
using System.Linq;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Threading;
using System.Security.Cryptography;

namespace SecondLook;

public record ThreadRef(string provider, string id, string title,string? model=null,string? profileKey=null)
{
    public string ReadPreference()=>File.Exists(FileName)?Encoding.UTF8.GetString(
        ProtectedData.Unprotect(File.ReadAllBytes(FileName),Encoding.UTF8.GetBytes(id),DataProtectionScope.CurrentUser)):"";
    public string Display => $"{title}   ·   {id[..8]}";
    public string FileName => Path.Combine(Community.Data, provider+"-"+Guid.Parse(id)+".bin");
}
public record Line(string role,string text);
public record Advice(string decision,string goal,string why,string change,string draft,string? error)
{
    public Sketch? sketch {get;init;}
    public string? mark {get;init;}
    public string? angle {get;init;}
    public string? timing {get;init;}
    public string? signal {get;init;}
    public string? method {get;init;}
    public string? routeReason {get;init;}
    public string? receipt {get;init;}
    public string? evidence {get;init;}
    internal bool Standby => routeReason=="standby" && decision=="probe" && receipt!=null;
    public int turns {get;init;}=-1;
    public bool Optional => signal=="opportunity" || decision=="explore";
    public string? outcome {get;init;}
    public string? priorAngle {get;init;}
    public string? contextTag {get;init;}
    internal string? Caption=>outcome=="gap"?"答复还漏了这点":Standby?"先看主 AI 怎么答":decision=="probe"?"核对一下":signal switch {
        "correction"=>"我改判了","opportunity"=>"新机会","stop"=>"可以停了","drift"=>"回看目标",
        "sycophancy"=>"AI 在顺着说","evidence_gap"=>"验证层级不足",
        _=>angle switch {
        "reframe"=>"还有条路","drift"=>"回看目标","oppose"=>"有个反例",
        "blind"=>"有个前提","choose"=>"如何取舍",_=>null
    }};
    public long observedAt {get;init;}
    public long receivedAt {get;init;}
    public long readyAt {get;init;}
}

public partial class MainWindow : Window
{
    ThreadRef? selected;
    string? model;
    Line[] history=Array.Empty<Line>();
    string preference="";
    CancellationTokenSource? active;
    int version;
    bool loading;
    string originalAdvice="";
    bool comparing;
    bool exploring;
    bool copying;
    bool retired;
    string FullText(string extra)=>Box.Text+Environment.NewLine+extra;
    internal Func<Task<bool>>? VerifySource {get;set;}
    internal string? EditedText=>Proposed.Text==originalAdvice?null:Proposed.Text;
    internal void RestoreEdit(string value)=>Proposed.Text=value;

    internal void RetireAdvice()
    {
        if(!IsSuggestion || InPerspective || Confirming || Inserting)return;
        if(EditedText==null){Close();return;}
        // Preserve user edits when a later answer invalidates their source.
        retired=true;
        UpdateActions();
        Hint.Text="原对话已更新";
        Status.Text="旧建议已过期，保留你的编辑供手动选取。";
        Status.ToolTip=null;
    }
    void Edited(object sender,TextChangedEventArgs e)
    {
        if(CopyNew==null || CopyFull==null || UndoEdit==null || Proposed==null)return;
        UpdateActions();
        if(comparing)FillComparison();
    }
    void UpdateActions()
    {
        UndoEdit.Visibility=EditedText==null?Visibility.Collapsed:Visibility.Visible;
        AppendNew.IsEnabled=CopyFull.IsEnabled=CopyNew.IsEnabled=!retired && !copying && !string.IsNullOrWhiteSpace(Proposed.Text);
        if(exploring){
            CopyNew.Content="复制补句";
            Compare.IsEnabled=comparing || !string.IsNullOrWhiteSpace(Proposed.Text);
            return;
        }
        Compare.IsEnabled=true;
        CopyNew.Content=EditedText!=null?"复制当前稿":IsInsight?"复制追问":"复制建议";
    }
    void UndoChanges(object sender,RoutedEventArgs e)
    {
        Proposed.Text=originalAdvice;
    }
    void ToggleComparison(bool show)
    {
        comparing=show;
        Proposed.Visibility=show?Visibility.Collapsed:Visibility.Visible;
        Comparison.Visibility=show && !exploring?Visibility.Visible:Visibility.Collapsed;
        FullPreview.Visibility=show && exploring?Visibility.Visible:Visibility.Collapsed;
        ExploreTip.Visibility=exploring && !show?Visibility.Visible:Visibility.Collapsed;
        Compare.Content=show?"返回编辑":exploring?"预览整段":"对照原文";
        DraftLabel.Text=exploring?(show?"整段预览 · 蓝色为补句":"可选补句 · 可编辑"):
            show?"改动对照":IsInsight?"追问 · 可编辑":"建议稿 · 可编辑";
        UpdateActions();
        if(show)FillComparison();
        else{Before.Inlines.Clear();After.Inlines.Clear();Merged.Inlines.Clear();}
    }
    void ShowComparison(object sender,RoutedEventArgs e)
    {
        ToggleComparison(!comparing);
        if(!comparing)Proposed.Focus();
    }
    void FillComparison()
    {
        if(exploring){
            Merged.Inlines.Clear();
            Merged.Inlines.Add(new Run(FullText("")));
            Merged.Inlines.Add(new Run(Proposed.Text){
                Background=(Brush)FindResource("ExploreAdded"),Foreground=(Brush)FindResource("ExploreInk")
            });
            // Keep the end of the source next to the appended sentence, even on long drafts.
            FullPreview.ScrollToEnd();
            return;
        }
        // Keep emoji, diacritics and surrogate pairs intact. Bound the work
        // on long drafts by comparing the unchanged edges first.
        static string[] Elements(string s)
        {
            var positions=StringInfo.ParseCombiningCharacters(s);
            return positions.Select((start,i)=>s[start..(i+1<positions.Length?positions[i+1]:s.Length)]).ToArray();
        }
        var a=Elements((Box.Text??"").ReplaceLineEndings("\n"));
        var b=Elements(Proposed.Text.ReplaceLineEndings("\n"));
        var left=new bool[a.Length];var right=new bool[b.Length];
        int first=0,endA=a.Length,endB=b.Length;
        while(first<endA && first<endB && a[first]==b[first]){
            left[first]=right[first]=true;first++;
        }
        while(endA>first && endB>first && a[endA-1]==b[endB-1])
            left[--endA]=right[--endB]=true;
        int m=endA-first,n=endB-first;
        if(m>0 && n>0 && (long)m*n<=1_000_000){
            var lcs=new int[m+1,n+1];
            for(int i=m-1;i>=0;i--)
                for(int j=n-1;j>=0;j--)
                    lcs[i,j]=a[first+i]==b[first+j]?1+lcs[i+1,j+1]:Math.Max(lcs[i+1,j],lcs[i,j+1]);
            for(int i=0,j=0;i<m && j<n;){
                if(a[first+i]==b[first+j]){
                    int start=i;
                    while(i<m && j<n && a[first+i]==b[first+j]){i++;j++;}
                    int count=i-start;
                    // A lone matching syllable in a rewritten sentence is noise.
                    if(count>=2 || m+n<12){
                        Array.Fill(left,true,first+start,count);
                        Array.Fill(right,true,first+j-count,count);
                    }
                }else if(lcs[i+1,j]>=lcs[i,j+1])i++;else j++;
            }
        }
        void Draw(TextBlock target,string[] parts,bool[] same,bool old)
        {
            target.Inlines.Clear();
            for(int i=0;i<parts.Length;){
                int end=i+1;
                while(end<parts.Length && same[end]==same[i])end++;
                var run=new Run(string.Concat(parts[i..end]));
                if(!same[i]){
                    run.Background=(Brush)FindResource(old?"Removed":"Added");
                    if(old && end-i<=8)run.TextDecorations=TextDecorations.Strikethrough;
                    if(old)run.Foreground=(Brush)FindResource("DeletedInk");
                }
                target.Inlines.Add(run);i=end;
            }
        }
        Draw(Before,a,left,true);Draw(After,b,right,false);
    }
    public void UpdateInput(Anchor box)
    {
        if(dismissed)return;
        if(!IsSame(box)){Close();return;}
        if(box.Text==Box.Text){Box=box;return;}
        if(InPerspective){
            if(independent || IsSuggestion){Close();return;}
            BackFromRethink(this,new RoutedEventArgs());
        }
        if(loading)return;
        if(IsSuggestion){Close();return;}
        Box=box;ShowText();ResetReview();Status.Text=Usage;
    }
    const string Usage="原话留在输入框里。建议只给你看，不代发。";
    public Anchor Box {get;private set;}
    bool dismissed;
    public bool IsSuggestion {get;private set;}
    public bool IsInsight=>IsSuggestion && Box.Text=="";
    public bool HelpOpen {get;private set;}
    public event Action? Released;
    internal double DesignWidth {get;}
    internal double DesignMaxHeight {get;}
    public MainWindow(Anchor box,bool rethink=false,string mode="auto")
    {
        requestedMode=mode;independent=rethink;Box=box;InitializeComponent();
        IsVisibleChanged+=(_,_)=>{if(!IsVisible)picker.Close();};
        InitPreview();
        DesignWidth=Width;DesignMaxHeight=MaxHeight;
        SizeChanged+=(_,_)=>{if(IsVisible)Nudge.Place(this,Box);};
        Auto.IsChecked=(Application.Current as App)?.Automatic==true;
        bool opened=false;
        Loaded+=(_,_)=>{
            if(opened)return;
            opened=true;
            TideMotion.Reveal(Surface,.76);
            if(IsSuggestion)TracePhrase();
            if(independent)BeginRethink();
            else if(!IsSuggestion)Refresh(this,new RoutedEventArgs());
        };
        Closed+=(_,_)=>{dismissed=true;lifetime.Cancel();CancelPerspective();active?.Cancel();Released?.Invoke();};
        if(independent){
            Intro.Visibility=Scroll.Visibility=AdviceFooter.Visibility=HeaderActions.Visibility=Visibility.Collapsed;
            Hint.Text="另想一下";
        }else ShowText();
    }
    void ShowText()
    {
        Count.Text=$"{Box.Text?.Length??0} 字";
        Hint.Text=Box.Platform+" · 手动复核";
    }
    public bool IsSame(Anchor? next) =>
        next!=null && next.Window==Box.Window && next.Platform==Box.Platform && next.Key==Box.Key && next.Page==Box.Page;
    async Task<bool> Unchanged()
    {
        if(InPerspective && Application.Current is App app && app.IsParked(this))return !dismissed;
        var box=await Task.Run(()=>NativeBox.Inspect(Box.Window,true,true,false));
        return !dismissed && IsSame(box) && box!.Text==Box.Text;
    }
    internal RunTrace? ReviewTrace;
    RunTrace? deepTrace,nestTrace,appendTrace;
    internal event Action? SuggestionDismissed;
    internal event Action? SuggestionCopied;
    void Dismiss(object sender,RoutedEventArgs e)
    {
        if(IsSuggestion && !InPerspective && (sender==CloseButton || sender==this))
            SuggestionDismissed?.Invoke();
        var original=Box.Window;
        bool focused=IsVisible && NativeBox.GetForegroundWindow()==new WindowInteropHelper(this).Handle;
        Close();
        if(focused && NativeBox.GetForegroundWindow()==IntPtr.Zero)NativeBox.SetForegroundWindow(original);
    }
    void Arm(object sender,RoutedEventArgs e)
    {
        (Application.Current as App)?.SetAutomatic(Auto.IsChecked==true);
        Status.Text=Auto.IsChecked!=true?"已切换为手动，按需复核。":
            (Application.Current as App)?.Quiet==true?"已开启实时复核，有建议时只在右侧提醒。":"收起后，新输入有建议时会自动显示。";
    }
    long foldAt;
    bool brief,previewOnly;
    Advice? glimpse;
    readonly DispatcherTimer retreat=new(){Interval=TimeSpan.FromMilliseconds(680)};
    void InitPreview(){
        MouseEnter+=(_,_)=>retreat.Stop();
        MouseLeave+=(_,_)=>{if(previewOnly)retreat.Start();};
        PreviewMouseDown+=(_,_)=>previewOnly=false;
        PreviewMouseWheel+=(_,_)=>previewOnly=false;
        PreviewKeyDown+=(_,_)=>previewOnly=false;
        Closed+=(_,_)=>retreat.Stop();
        retreat.Tick+=(_,_)=>{
            retreat.Stop();
            if(!previewOnly||dismissed||!IsVisible||IsMouseOver||IsActive||Inserting||Confirming||
               InPerspective||ModeOpen||EditedText!=null||brief||glimpse==null)return;
            ShowBrief(glimpse);
            TideMotion.Reveal(Surface,.95);
        };
    }
    // Prefer a clause boundary for short two-line summaries. Only the
    // available measure changes: the original string and copy actions do not.
    static void BalanceLine(TextBlock block,string text,double available)
    {
        block.MaxWidth=double.PositiveInfinity;
        if(string.IsNullOrEmpty(text) || text.Length>110 || text.Contains('\n'))return;
        var face=new Typeface(block.FontFamily,block.FontStyle,block.FontWeight,block.FontStretch);
        double dpi=VisualTreeHelper.GetDpi(block).PixelsPerDip;
        double Width(string s)=>new FormattedText(s,block.Language.GetEquivalentCulture(),
            FlowDirection.LeftToRight,face,block.FontSize,block.Foreground,dpi).WidthIncludingTrailingWhitespace;
        double total=Width(text);
        if(total<=available)return;
        if(total>available*2){
            // Leave a legible last line when a third line would hold only
            // a character or two. Never add a fourth line or elide more text.
            if(total<available*2.34){
                double size=block.FontSize;
                double width=Math.Ceiling(total/(size*3)+.95)*size+2;
                var check=new FormattedText(text,block.Language.GetEquivalentCulture(),
                    FlowDirection.LeftToRight,face,size,block.Foreground,dpi){
                    MaxTextWidth=width-1,LineHeight=block.LineHeight
                };
                if(check.Height<=3*block.LineHeight+.1)block.MaxWidth=width;
            }
            return;
        }
        // Leave a few DIPs for rounding under the fractional dock transform.
        double best=double.PositiveInfinity;
        for(int i=1;i<text.Length-1;i++){
            if(!"。，、；！？：,;!? ".Contains(text[i]))continue;
            double left=Width(text[..(i+1)]),right=Width(text[(i+1)..]);
            if(left+4<=available && right<=left && left<best)best=left;
        }
        if(double.IsFinite(best))block.MaxWidth=Math.Ceiling(best)+3;
    }
    internal void ShowBrief(Advice advice)
    {
        if(!IsSuggestion || InPerspective)return;
        bool risk=advice.decision is "challenge" or "probe" || advice.signal is "risk" or "correction" or "drift" or "sycophancy" or "evidence_gap";
        bool next=risk || advice.angle=="reframe" || advice.signal is "opportunity" or "stop";
        if(brief)return;
        glimpse=advice;previewOnly=false;
        brief=true;Sky.InvalidateVisual();
        foldAt=Environment.TickCount64+(risk?30000:16000);
        BriefWhy.Text=advice.why;
        BriefNext.Text=next?advice.change:"";
        BalanceLine(BriefWhy,BriefWhy.Text,329);
        BalanceLine(BriefNext,BriefNext.Text,338);
        BriefNext.Visibility=When(next);
        BriefAccent.Background=TideScene.Ink(risk?0xffc080u:0x92e4c9u);
        Sky.Round=true;Horizon.Height=0;Headline.Visibility=Visibility.Collapsed;
        Scroll.Visibility=AdviceFooter.Visibility=HeaderActions.Visibility=Visibility.Collapsed;
        Brief.Visibility=Visibility.Visible;
        MouseMove+=RevealBrief;
        PreviewKeyDown+=RevealBrief;
    }
    internal bool FoldDue=>brief && Environment.TickCount64>=foldAt && !IsMouseOver && !IsActive;
    void OpenBrief(object sender,MouseButtonEventArgs e){e.Handled=true;ExpandBrief();}
    void RevealBrief(object sender,InputEventArgs e){
        if(!CloseButton.IsMouseOver && (!IsMouseOver || Brief.IsMouseOver || e is KeyEventArgs)){
            previewOnly=e is MouseEventArgs && Mouse.LeftButton==MouseButtonState.Released;
            ExpandBrief();
        }
    }
    internal event Action? BriefExpanded;
    void ExpandBrief(){
        if(!brief)return;
        brief=false;
        Sky.Round=false;Sky.InvalidateVisual();
        DisplayHeadline();
        TideMotion.Reveal(Surface);
        MouseMove-=RevealBrief;
        PreviewKeyDown-=RevealBrief;
        Brief.Visibility=Visibility.Collapsed;
        HeaderActions.Visibility=Scroll.Visibility=AdviceFooter.Visibility=Visibility.Visible;
        BriefExpanded?.Invoke();
    }
    public void ShowAdvice(string modelName,Advice advice)
    {
        IsSuggestion=true;
        model=modelName;
        Present(advice);
        if(IsInsight){
            Hint.Text=advice.Caption??"答后追问";
            DraftLabel.Text="追问 · 可编辑";
            CopyNew.Content="复制追问";
        }
        Status.Text=AppendNew.Visibility==Visibility.Visible
            ?(IsInsight?"填入草稿，不会发送":"保留原文，只追加补句")
            :"复制后由你决定是否使用";
        if(advice.decision=="probe")AppendNew.Content="补入核查";
        else if(advice.Optional)AppendNew.Content="补入想法";
        long end=advice.readyAt>0?advice.readyAt:Environment.TickCount64;
        var timing=advice.observedAt==0?"":$"  ·  {(end-advice.observedAt)/1000.0:F1} 秒";
        Status.ToolTip=$"{modelName}{timing}\n{advice.timing}".Trim();
    }
    internal static Process StartPython(string script,params string[] args)
    {
        var si=new ProcessStartInfo(Community.Python){
            UseShellExecute=false,CreateNoWindow=true,RedirectStandardOutput=true,RedirectStandardInput=true,
            RedirectStandardError=true,StandardOutputEncoding=Encoding.UTF8,StandardInputEncoding=new UTF8Encoding(false),
            WorkingDirectory=Community.Engine
        };
        si.Environment["SECONDLOOK_AGY"]=Community.Agy?"1":"0";
        if(script!="context.py" && Community.Codex() is {} codex)si.Environment["CODEX_APP_RUNTIME_CLI_PATH"]=codex;
        foreach(var s in new[]{"-I","-B","-X","utf8",Path.Combine(Community.Engine,script)}.Concat(args))si.ArgumentList.Add(s);
        return Process.Start(si)!;
    }
    internal static async Task<T> Python<T>(string script,string[] args,object? input=null,CancellationToken ct=default)
    {
        using var p=StartPython(script,args);
        using var limit=CancellationTokenSource.CreateLinkedTokenSource(ct);
        limit.CancelAfter(TimeSpan.FromSeconds(input==null?14:165));
        using var registration=limit.Token.Register(()=>{try{p.Kill(true);}catch{}});
        var output=p.StandardOutput.ReadToEndAsync();
        var err=p.StandardError.ReadToEndAsync();
        if(input!=null)await p.StandardInput.WriteAsync(JsonSerializer.Serialize(input));
        p.StandardInput.Close();
        await p.WaitForExitAsync();
        await err;
        ct.ThrowIfCancellationRequested();
        if(p.ExitCode!=0 || limit.IsCancellationRequested)throw new InvalidDataException();
        return JsonSerializer.Deserialize<T>(await output)??throw new InvalidDataException();
    }
    void ResetReview()
    {
        version++;
        active?.Cancel();
        AppendNew.Visibility=Headline.Visibility=Visibility.Collapsed;
        Horizon.Height=39;Sky.State("idle");AdviceSketch.Set(null);
        exploring=false;
        ToggleComparison(false);originalAdvice="";
        CopyFull.Visibility=Visibility.Collapsed;
        Card.Visibility=Visibility.Collapsed;
        Proposed.Clear();Proposed.ClearUndo();
        Goal.Text=Why.Text=Change.Text="";
        CopyNew.Visibility=Visibility.Collapsed;
        HelpButton.Visibility=Visibility.Visible;ShowText();
        Intro.Visibility=Visibility.Visible;
        Enable();
    }
    void Enable()
    {
        bool ready=selected!=null && model!=null && !loading;
        bool writing=!string.IsNullOrWhiteSpace(Box.Text);
        RethinkButton.IsEnabled=active==null && (ready || IsSuggestion);
        Review.IsEnabled=active!=null || (ready && writing);
        if(Box.Text?.Length>8000){Review.IsEnabled=active!=null;Status.Text="草稿超过 8000 字，暂不复核。";}
        History.IsEnabled=PrefButton.IsEnabled=ready && active==null;
        Auto.IsEnabled=active==null;
        RefreshButton.IsEnabled=Threads.IsEnabled=!loading && active==null;
    }
    void ResetSource()
    {
        BindPractice(null);
        selected=null;model=null;preference="";
        Preference.Clear(); Preference.ClearUndo();Prefs.Visibility=Visibility.Collapsed;
        PrefButton.Content="本对话偏好";
        history=Array.Empty<Line>(); History.IsChecked=false;Peek.Visibility=Visibility.Collapsed;Recent.Clear();
        ResetReview();
    }
    async void Refresh(object sender,RoutedEventArgs e)
    {
        if(loading || active!=null)return;

        loading=true;ResetSource();Threads.ItemsSource=null;
        SelectHint.Visibility=Visibility.Visible;
        Model.Text="正在读取本机对话…";
        try
        {
            var now=await Task.Run(()=>NativeBox.Inspect(Box.Window,true,true,false));
            if(dismissed)return;
            if(!IsSame(now)){Close();return;}
            Box=now!;ShowText();
            var menu=(await Python<ThreadRef[]>("context.py",new[]{"menu",Box.Platform})).Where(t=>t.provider==Box.Platform).ToArray();
            if(dismissed)return;
            Threads.ItemsSource=menu;
            Model.Text=menu.Length>0?"手动复核可预览近期问答，实时前文在托盘设置。":"当前平台暂无可复核的会话。";
            loading=false;
            var matches=menu.Where(x=>x.title==Box.Page).ToArray();
            if(matches.Length==1)Threads.SelectedItem=matches[0];
            else Model.Text=menu.Length==0?"没有可用的同平台对话。":"未唯一匹配，请在列表中选择当前对话。";
        }
        catch{Model.Text="读取失败，请检查 Python 和平台本地记录。";}
        finally{if(Threads.SelectedIndex<0)loading=false;Enable();}
    }
    async void Choose(object sender,SelectionChangedEventArgs e)
    {
        if(loading || Threads.SelectedItem is not ThreadRef item)return;
        loading=true;ResetSource();selected=item;SelectHint.Visibility=Visibility.Collapsed;
        Model.Text="核对对话和模型…";Status.Text=Usage;
        try
        {
            model=await Python<string>("context.py",new[]{"model",item.provider,item.id});
            BindPractice(item.profileKey);
            Model.Text=$"最近使用   {model}";
            if(dismissed)return;
            if(File.Exists(item.FileName))
            {
                preference=item.ReadPreference();
                Preference.Text=preference;PrefButton.Content="已附对话偏好";
            }
        }
        catch{model=null;Model.Text="无法核实模型或读取偏好。请刷新，未换用其他模型。";}
        finally{loading=false;Enable();}
    }
    async void ReadContext(object sender,RoutedEventArgs e)
    {
        if(selected==null)return;
        ResetReview();history=Array.Empty<Line>();
        Recent.Clear();Peek.Visibility=Visibility.Collapsed;
        if(History.IsChecked!=true){Status.Text="本次不附问答。";return;}
        loading=true;Enable();
        try
        {
            history=await Python<Line[]>("context.py",new[]{selected.provider,selected.id});
            Recent.Text=string.Join("\n\n",history.Select(r=>(r.role=="user"?"我 · ":"助手 · ")+r.text));
            Peek.Visibility=Visibility.Visible;Peek.IsExpanded=true;
            Status.Text="请核对将随草稿发出的节选。有敏感信息请取消勾选。";
        }
        catch{History.IsChecked=false;Status.Text="无法核对记录来源。未附上下文。";}
        finally{loading=false;Enable();}
    }
    void TogglePref(object sender,RoutedEventArgs e)
    {

        Prefs.Visibility=Prefs.IsVisible?Visibility.Collapsed:Visibility.Visible;
        Preference.Text=preference;
    }
    void SavePref(object sender,RoutedEventArgs e)
    {
        if(selected==null || active!=null)return;
        try
        {
            string text=Preference.Text.Trim(),file=selected.FileName;
            if(text.Length==0)File.Delete(file);
            else{
                Directory.CreateDirectory(Path.GetDirectoryName(file)!);
                File.WriteAllBytes(file,ProtectedData.Protect(Encoding.UTF8.GetBytes(text),Encoding.UTF8.GetBytes(selected.id),DataProtectionScope.CurrentUser));
            }
            preference=text;PrefButton.Content=text.Length==0?"本对话偏好":"已附对话偏好";
            Prefs.Visibility=Visibility.Collapsed;ResetReview();
            Status.Text=text.Length==0?"已清除本对话偏好。":"已在本机加密保存，仅用于这条对话。";
        }
        catch {Status.Text="无法保存偏好。";}
    }
    async void Start(object sender,RoutedEventArgs e)
    {

        if(InPerspective)return;
        if(active!=null){active.Cancel();return;}
        if(!Review.IsEnabled || selected==null || model==null)return;
        if(selected.provider!=Box.Platform){Status.Text="对话平台已变化，请刷新。";return;}
        if(Prefs.IsVisible && Preference.Text.Trim()!=preference){Status.Text="请先保存偏好，或收起偏好以放弃修改。";return;}
        ResetReview();
        using var request=new CancellationTokenSource();
        active=request;int snapshot=version;
        var trace=ReviewLedger.Start(Track.手动,selected.provider);
        Enable();Progress.Visibility=Visibility.Visible;
        Review.Content="停止等待";Status.Text=$"{model} 正在复核…";
        long started=Environment.TickCount64;
        var elapsed=new DispatcherTimer{Interval=TimeSpan.FromSeconds(1)};
        elapsed.Tick+=(_,_)=>{
            if(snapshot!=version || active!=request || dismissed)return;
            var seconds=(Environment.TickCount64-started)/1000;
            Status.Text=seconds<20?$"{model} 复核中 · {seconds} 秒":$"等待 {model} 返回 · {seconds} 秒。可以停止，原文会保留。";
        };
        elapsed.Start();
        try
        {
            if(!await Unchanged()){Status.Text="输入或对话已变化，请刷新，未提交。";return;}
            if(request.IsCancellationRequested || dismissed)return;
            trace?.Mark(Step.请求);
            var advice=await Python<Advice>("review.py",Array.Empty<string>(),
                new {selected.provider, selected.id,model,history,preference,draft=Box.Text,
                     practice=OutcomePractice.Enabled(selected.profileKey)},request.Token);
            if(snapshot!=version || request.IsCancellationRequested)return;
            if(!await Unchanged()){Status.Text="原输入已变，旧建议已丢弃。请刷新。";return;}
            trace?.Decision(advice,Box.Text,selected.id);
            if(advice.error!=null){Status.Text=advice.error;return;}
            ReviewTrace=trace;
            if(IsVisible && advice.decision!="keep" && advice.draft.Trim()!=Box.Text?.Trim())trace?.Mark(Step.展示);
            Present(advice);
        }
        catch(Exception){if(!request.IsCancellationRequested)trace?.Mark(Step.失败);if(version==snapshot)Status.Text=request.IsCancellationRequested?"已取消。平台可能已计入本次用量。":"未能取得复核结果，保留原文。";}
        finally{
            trace?.Finish(request.IsCancellationRequested);
            elapsed.Stop();active=null;Review.Content="手动复核";Progress.Visibility=Visibility.Collapsed;Enable();
        }
    }
    void DisplayHeadline(){
        bool show=Why.Text.Length is >0 and <=44 && !Why.Text.Contains('\n');
        Headline.Visibility=When(show);Why.Visibility=When(!show);
        if(show)BalanceLine(Headline,Why.Text,329);
        BalanceLine(Change,Change.Text,392);
        Horizon.Height=show||brief?0:39;
    }
    void Present(Advice advice)
    {
        if(advice.decision=="keep" || advice.draft.Trim()==Box.Text?.Trim())
        {
            Status.Text="原话已经清楚了。"+advice.why;
            return;
        }
        exploring=(advice.decision is "explore" or "probe") && !string.IsNullOrWhiteSpace(Box.Text);
        Hint.Text=advice.Caption??(exploring?"多看一种可能":advice.decision=="challenge"?"换个思路试试":"可以这样说");
        Rewrite.Tag=exploring?"explore":null;
        Branch.Visibility=CopyFull.Visibility=exploring?Visibility.Visible:Visibility.Collapsed;
        UndoEdit.Content=exploring?"还原补句":"还原建议";
        AutomationProperties.SetName(Proposed,exploring?"可选补句":IsInsight?"建议追问":"建议稿");
        CopyNew.ToolTip=exploring?"只复制补句，方便粘贴到原文之后":"仅复制，不代发";
        var accent=(Brush)FindResource(exploring?"ExploreInk":"Sea");
        bool adopt=IsSuggestion&&(exploring||IsInsight)&&Box.Page!=null;
        CopyNew.Background=adopt?Brushes.Transparent:accent;
        CopyNew.Foreground=adopt?accent:Brushes.White;
        CopyNew.Padding=adopt?new Thickness(8,5,8,5):new Thickness(15,9,15,9);
        DraftLabel.Foreground=accent;
        HelpButton.Visibility=Visibility.Collapsed;
        Goal.Text=advice.goal;Why.Text=advice.why;Change.Text=advice.change;
        Accent.Background=advice.decision=="challenge"?new SolidColorBrush(Color.FromRgb(198,129,69)):accent;
        DisplayHeadline();
        Sky.State("ready");
        Phrase.Text=advice.mark??"";Excerpt.Visibility=When(Has(Phrase.Text));
        AnswerQuote.Text=IsInsight && Has(advice.evidence)?"主 AI 原话  「"+advice.evidence+"」":"";
        AnswerExcerpt.Visibility=When(Has(AnswerQuote.Text));
        AdviceSketch.Set(advice.sketch);
        AppendNew.Visibility=When(adopt);
        originalAdvice=advice.draft;
        Proposed.Text=originalAdvice;Proposed.ClearUndo();
        ToggleComparison(false);
        Compare.Visibility=string.IsNullOrWhiteSpace(Box.Text)?Visibility.Collapsed:Visibility.Visible;
        CopyNew.Visibility=Visibility.Visible;
        Card.Visibility=Visibility.Visible;Intro.Visibility=Visibility.Collapsed;Peek.IsExpanded=false;
        Status.Text=model??"建议可编辑";
        Status.ToolTip=advice.timing;
        _=Dispatcher.BeginInvoke(()=>Scroll.ScrollToHome(),DispatcherPriority.Loaded);
    }
    bool MayCopy=>!dismissed && IsVisible && !(Application.Current is App app && app.IsParked(this));
    async void Copy(object sender,RoutedEventArgs e)
    {
        var text=Proposed.Text;
        bool full=sender==CopyFull;
        if(retired || !MayCopy || InPerspective || copying || (full && !exploring) || string.IsNullOrWhiteSpace(text))return;
        var source=Box;
        int snapshot=version;
        bool Current()=>!dismissed && !retired && snapshot==version && Proposed.Text==text && IsSame(source) && Box.Text==source.Text;
        copying=true;UpdateActions();
        try{
            if(VerifySource!=null && !await VerifySource()){
                if(Current())Status.Text="建议已过期或对话已变化。请收起后重新复核。";
                return;
            }
            if(!Current())return;
            bool unchanged=await Unchanged();
            if(!Current())return;
            if(!unchanged){
                if(IsSuggestion){Close();return;}
                ResetReview();Status.Text="原输入已变，旧建议已丢弃。";return;
            }
            if(!MayCopy)return;
            try{Clipboard.SetText(full?FullText(text):text);}
            catch{ReviewTrace?.Mark(Step.操作失败);Status.Text="剪贴板正忙，请重试。";return;}
            ReviewTrace?.Mark(Step.复制);
            if(text==originalAdvice)SuggestionCopied?.Invoke();
            Dismiss(sender,e);
        }
        catch{if(Current())Status.Text="无法核对当前对话，未复制。请重试。";}
        finally{copying=false;if(!dismissed)UpdateActions();}
    }
    // This view borrows the existing window. Never replace the live edit or its cache.
    readonly bool independent;
    string previousHint="";
    double previousOffset;
    CancellationTokenSource? perspectiveWork;
    // Each opened card owns its opinions, discussion and simulation.
    readonly ModePicker picker=new();
    string requestedMode;
    internal bool ModeOpen=>picker.IsOpen;
    internal event Action? ParkRequested;
    internal Perspective? Displayed=>PerspectiveCard.DataContext as Perspective;
    internal bool ThinkingNow=>perspectiveWork!=null;
    internal bool HasPerspectiveError=>RethinkError.Visibility==Visibility.Visible;
    internal void Rebind(Anchor box)=>Box=box;
    internal void Reopened(){if(Displayed!=null && IsVisible)deepTrace?.Mark(Step.展示);}
    void Park(object sender,RoutedEventArgs e){
        if(InPerspective && !copyPending)ParkRequested?.Invoke();
    }
    bool copyPending;
    void EmptyPref(object sender,RoutedEventArgs e){
        Preference.Clear();Preference.Focus();
        Status.Text="点「保存偏好」后清除本机记录。";
    }
    void ChooseMode(object sender,RoutedEventArgs e)
    {
        if(ThinkingNow || active!=null || copying || loading)return;
        picker.Show((FrameworkElement)sender,id=>{
            if(dismissed || ThinkingNow)return;
            requestedMode=id;BeginRethink();
        },Displayed!=null);
    }
    void ResetTools()
    {
        ResetNest();
        Messages.Children.Clear();Question.Clear();Question.ClearUndo();
        Sandbox.DataContext=null;Routes.ItemsSource=null;
        ParkButton.Visibility=ChangeMode.Visibility=Reading.Visibility=Pages.Visibility=ToolsFooter.Visibility=
            Conversation.Visibility=Sandbox.Visibility=LocalPrefs.Visibility=TryBody.Visibility=
            TryDecision.Visibility=KeepRatings.Visibility=Visibility.Collapsed;
        RethinkFooter.Visibility=RethinkScroll.Visibility=Visibility.Visible;
        PlanTab.IsChecked=Unsure.IsChecked=true;
        ExtraReady();
        Helpful.IsEnabled=Unhelpful.IsEnabled=true;
        RatingStatus.Text=LocalSummary.Text="";
        ClearRatings.Content="清除计数";
        ChatIntro.Visibility=TryIntro.Visibility=Visibility.Visible;
        CloseButton.ToolTip="收起 · Esc";
    }
    void ExtraReady(){
        CancelExtra.Visibility=Visibility.Collapsed;
        Pages.IsEnabled=Question.IsEnabled=true;
        ChangeMode.IsEnabled=true;
        StartTry.IsEnabled=true;
        SubmitAsk.IsEnabled=Has(Question.Text);
        NestControls();
    }
    void SelectPage(object sender,RoutedEventArgs e)=>Page((RadioButton)sender);
    void Page(RadioButton tab)
    {
        if(ThinkingNow || Displayed is not Perspective result)return;
        tab.IsChecked=true;
        bool ask=tab==AskTab,run=tab==TryTab,done=Sandbox.DataContext is Experiment;
        Conversation.Visibility=Composer.Visibility=SubmitAsk.Visibility=When(ask);
        Sandbox.Visibility=When(run);
        StartTry.Visibility=When(run && !done);
        ResetTry.Visibility=When(run && done);
        DiscussTry.Visibility=When(run && done && TryDecision.Visibility==Visibility.Visible);
        ToolsFooter.Visibility=When(ask || run || tab==NestTab);
        RethinkFooter.Visibility=RethinkScroll.Visibility=When(tab==PlanTab);
        LocalPrefs.Visibility=When(tab==RateTab);
        ToolStatus.Text=ask?"本次追问使用一次平台额度":done?"模拟结果 · 重选不再请求模型":"生成情境使用一次平台额度";
        NestScroll.Visibility=When(tab==NestTab);
        if(tab==NestTab)RenderNest(result);
        NestControls();
        if(tab==RateTab){
            AutoLearn.IsChecked=result.Learning;
            RatingTitle.Text="这次「"+ModePicker.Name(result.mode)+"」适合你吗？";
            try{LocalSummary.Text=result.Feedback;}catch{RatingStatus.Text="无法读取本机记录。";}
        }
        if(ask){Question.Focus();Question.CaretIndex=Question.Text.Length;}
    }
    void LearningClick(object sender,RoutedEventArgs e){
        if(Displayed is not Perspective result)return;
        try{
            result.SetLearning(AutoLearn.IsChecked==true);
            (Application.Current as App)?.ClearTrialHistory();
            LocalSummary.Text=result.Feedback;
            RatingStatus.Text=result.Learning?"会参考本机的近期信号。":"已关闭并清除自动学习计数，保留手动评价。";
        }catch{AutoLearn.IsChecked=result.Learning;RatingStatus.Text="未能保存设置。";}
    }
    void Rate(object sender,RoutedEventArgs e)
    {
        if(Displayed is not Perspective result)return;
        try{
            result.Rate(sender==Helpful);
            deepTrace?.Mark(sender==Helpful?Step.认可:Step.否定);
            Helpful.IsEnabled=sender!=Helpful;
            Unhelpful.IsEnabled=sender!=Unhelpful;
            RatingStatus.Text=(sender==Helpful?"已记下「有帮助」。":"已记下「不适合我」。")+"可以点另一项改选。";
            LocalSummary.Text=result.Feedback;
        }catch{RatingStatus.Text="本机反馈记录失败。";}
    }
    void ResetCounts(object sender,RoutedEventArgs e)
    {
        if(Displayed is not Perspective result)return;
        if(sender==ClearRatings && KeepRatings.Visibility!=Visibility.Visible){
            ClearRatings.Content="确认清除本目录计数";KeepRatings.Visibility=Visibility.Visible;return;
        }
        ClearRatings.Content="清除计数";KeepRatings.Visibility=Visibility.Collapsed;
        if(sender==KeepRatings)return;
        try{
            result.ResetRatings();(Application.Current as App)?.ClearTrialHistory();LocalSummary.Text=result.Feedback;
            Helpful.IsEnabled=Unhelpful.IsEnabled=true;
            RatingStatus.Text="已清除本平台在当前目录的反馈计数。";
        }catch{RatingStatus.Text="无法清除本机记录。";}
    }
    void QuestionChanged(object sender,TextChangedEventArgs e){
        if(QuestionHint==null || SubmitAsk==null)return;
        QuestionHint.Visibility=When(Question.Text.Length==0);
        SubmitAsk.IsEnabled=!ThinkingNow && Has(Question.Text);
    }
    void AskMore(object sender,RoutedEventArgs e){
        if(Has(Question.Text))ContinueReading(Question.Text.Trim());
    }
    void RunExperiment(object sender,RoutedEventArgs e)=>ContinueReading(null);
    void StopExtra(object sender,RoutedEventArgs e)
    {
        CancelPerspective();ExtraReady();
        ToolStatus.Text="已停止，平台可能已计入本次用量。";
    }
    async void ContinueReading(string? question,string? nestStep=null)
    {
        if(ThinkingNow || Displayed is not Perspective result || dismissed)return;
        using var request=new CancellationTokenSource();
        var token=request.Token;
        var trace=ReviewLedger.Start(nestStep!=null?Track.套娃:question!=null?Track.追问:Track.推演,Box.Platform);
        int snapshot=version;
        perspectiveWork=request;
        bool Current()=>!dismissed && perspectiveWork==request && snapshot==version && ReferenceEquals(result,Displayed);
        async Task<bool> Check(){
            bool valid=Current() && await Unchanged() && Current() && await result.StillCurrentAsync(Box,token);
            if(Current() && !valid)RethinkFailure("输入或对话已变化，旧卡片已失效。",false);
            return valid && Current();
        }
        ChangeMode.IsEnabled=Question.IsEnabled=SubmitAsk.IsEnabled=StartTry.IsEnabled=Pages.IsEnabled=false;
        CancelExtra.Visibility=Visibility.Visible;
        NestControls();
        ToolStatus.Text="正在核对来源…";
        try{
            if(!await Check())return;
            trace?.Mark(Step.请求);
            var source=Box;
            if(nestStep!=null){
                if(!CanStartLayer(nestStep))return;
                nestAttempts++;
                ToolStatus.Text=nestStep=="branch"?"正在独立换路，未附已有答案…":nestStep=="audit"?"正在检查第一层判断…":"正在核对第二层的改动…";
                var layer=await result.EvaluateAsync(nestStep,nestSecond,token);
                if(!await Check())return;
                if(Has(layer.error) || layer.step!=nestStep || !Has(layer.binding)){
                    trace?.Mark(Step.失败);ToolStatus.Text=layer.error??"未核实本层来源，原判已保留。";return;
                }
                nestTrace=trace;
                ReceiveLayer(result,layer);
            }else if(question!=null){
                ToolStatus.Text="另想正在回答，可收起等待。";
                var reply=await result.AskAsync(source,question,token);
                if(!await Check())return;
                if(Has(reply.error) || !Has(reply.answer)){trace?.Mark(Step.失败);ToolStatus.Text=reply.error??"未收到完整回答。";return;}
                ChatIntro.Visibility=Visibility.Collapsed;
                Bubble(question,true);
                Bubble(reply.answer,false);
                if(Has(reply.draft)){
                    var copy=new Button{Content="复制下一句",Tag=reply.draft,HorizontalAlignment=HorizontalAlignment.Right,
                        Style=(Style)FindResource("SmallAction"),Margin=new Thickness(0,0,0,10)};
                    copy.DataContext=trace;
                    copy.Click+=CopyPerspective;
                    Bubble(reply.draft,false,copy);
                }
                Question.Clear();Question.ClearUndo();
                Conversation.ScrollToEnd();
                ToolStatus.Text="继续追问每次使用一次平台额度";
            }else{
                ToolStatus.Text="正在推演，可收起等待。";
                var demo=await result.TryAsync(source,token);
                if(!await Check())return;
                if(Has(demo.error)){trace?.Mark(Step.失败);ToolStatus.Text=demo.error!;return;}
                Sandbox.DataContext=demo;
                TryIntro.Visibility=StartTry.Visibility=Visibility.Collapsed;
                TryBody.Visibility=ResetTry.Visibility=Visibility.Visible;
                ResetExperiment(this,new RoutedEventArgs());
            }
            trace?.Mark(Step.已完成);
        }catch{if(!token.IsCancellationRequested)trace?.Mark(Step.失败);if(Current())ToolStatus.Text=nestStep==null?"这次没有拿到结果，可以重试。":"未取得本层结果，先前的内容已保留。";}
        finally{
            trace?.Finish(token.IsCancellationRequested);
            if(perspectiveWork==request){perspectiveWork=null;ExtraReady();}
        }
    }
    void Bubble(string body,bool user,Button? copy=null)
    {
        var stack=new StackPanel();
        stack.Children.Add(new TextBlock{Text=user?"你":copy==null?"另想":"可以接着这样问",
            FontSize=13,FontWeight=FontWeights.Medium,Foreground=(Brush)FindResource(user?"ExploreInk":"Sea")});
        stack.Children.Add(new TextBlock{Text=body,LineHeight=24,FontSize=16,TextWrapping=TextWrapping.Wrap,Margin=new Thickness(0,4,0,3)});
        if(copy!=null)stack.Children.Add(copy);
        Messages.Children.Add(new Border{Child=stack,HorizontalAlignment=user?HorizontalAlignment.Right:HorizontalAlignment.Left,
            Background=(Brush)FindResource(user?"UserBubble":"ReplyBubble"),Padding=new Thickness(13,9,13,10),
            CornerRadius=user?new CornerRadius(13,13,2,13):new CornerRadius(13,13,13,2),
            Margin=new Thickness(user?32:0,0,user?0:16,10)});
    }

    sealed class PathView : System.ComponentModel.INotifyPropertyChanged
    {
        public Route Route {get;}
        public string Heading {get;}
        public Brush Surface {get;}
        public Brush Ink {get;}
        public string Action {get;private set;}="";
        public string Consequence {get;private set;}="";
        public Visibility Chosen {get;private set;}=Visibility.Collapsed;
        public event System.ComponentModel.PropertyChangedEventHandler? PropertyChanged;
        public PathView(Route route,string key,Brush surface,Brush ink){
            Route=route;Heading=key+"  ·  "+route.title;Surface=surface;Ink=ink;
        }
        public void Pick(Choice choice){
            Action="选了「"+choice.label+"」";Consequence=choice.outcome;
            Chosen=Visibility.Visible;
            PropertyChanged?.Invoke(this,new System.ComponentModel.PropertyChangedEventArgs(""));
        }
    }
    void ResetExperiment(object sender,RoutedEventArgs e){
        if(Sandbox.DataContext is not Experiment demo)return;
        Routes.ItemsSource=new[]{
            new PathView(demo.a,"A",(Brush)FindResource("ReplyBubble"),(Brush)FindResource("Sea")),
            new PathView(demo.b,"B",(Brush)FindResource("UserBubble"),(Brush)FindResource("ExploreInk"))
        };
        TryDecision.Visibility=DiscussTry.Visibility=Visibility.Collapsed;
        Unsure.IsChecked=true;Sandbox.ScrollToHome();
        ToolStatus.Text="这是推演。两边各选一步，再比较后果。";
    }
    void ChooseOutcome(object sender,RoutedEventArgs e){
        if(sender is not Button {Tag:PathView path,DataContext:Choice choice} button || Routes.ItemsSource is not PathView[] paths)return;
        path.Pick(choice);Unsure.IsChecked=true;
        bool done=paths.All(p=>p.Chosen==Visibility.Visible);
        TryDecision.Visibility=DiscussTry.Visibility=When(done);
        ToolStatus.Text=done?"推演完成 · 可以换一个选择":path==paths[0]?"再试试 B 的做法":"再试试 A 的做法";
        button.BringIntoView(new Rect(0,0,button.ActualWidth,button.ActualHeight+140));
    }
    void BringExperiment(object sender,RoutedEventArgs e)
    {
        if(Sandbox.DataContext is not Experiment demo || Routes.ItemsSource is not PathView[] paths)return;
        string vote=RouteA.IsChecked==true?"我倾向 A":RouteB.IsChecked==true?"我倾向 B":"我暂时拿不准";
        string Brief(string value,int n){
            if(value.Length<=n)return value;
            if(char.IsHighSurrogate(value[n-1]))n--;
            return value[..n]+"…";
        }
        string text="在推演「"+Brief(demo.scene,160)+"」里，"+string.Join("；",paths.Select(p=>
            Brief(p.Heading,60)+" "+Brief(p.Action,75)+"，推演结果为"+Brief(p.Consequence,200)))+
            "。"+vote+"。怎样通过实际验证判断哪种更合适？";
        if(Question.Text.Length+text.Length+Environment.NewLine.Length>Question.MaxLength){
            ToolStatus.Text="超出追问长度，请先整理已有草稿。";return;
        }
        Question.AppendText((Has(Question.Text)?Environment.NewLine:"")+text);
        Page(AskTab);
    }
    internal bool InPerspective=>Reading.Visibility==Visibility.Visible;
    void RequestRethink(object sender,RoutedEventArgs e){
        if(sender==RethinkButton)requestedMode="auto";
        BeginRethink();
    }
    static Visibility When(bool show)=>show?Visibility.Visible:Visibility.Collapsed;
    static bool Has(string? value)=>!string.IsNullOrWhiteSpace(value);
    void CancelPerspective()
    {
        var old=perspectiveWork;
        perspectiveWork=null;
        old?.Cancel();
    }
    void ClearPerspective()
    {
        ResetTools();
        Sky.State("idle");CompareSketch.Set(null);AppendNext.Visibility=Visibility.Collapsed;
        PerspectiveCard.DataContext=AlternativeCard.DataContext=CounterBand.DataContext=TargetText.DataContext=null;
        AlternativeScroll.ClearValue(FrameworkElement.MaxHeightProperty);
        ExpandDraft.Content="展开全文";
        StopRethink.Content="停止等待";
        StopRethink.ToolTip="平台可能已计入本次用量。";
        ComparisonText.ToolTip=null;ComparisonText.Text="";
        ComparingPanel.Visibility=Conclusion.Visibility=Visibility.Collapsed;
        Quotes.IsExpanded=false;
        PerspectiveCard.Visibility=CopyAlternative.Visibility=CopyFollowUp.Visibility=
            RetryRethink.Visibility=StopRethink.Visibility=Thinking.Visibility=RethinkError.Visibility=Visibility.Collapsed;
        RethinkStatus.Text=RethinkError.Text="";
        RethinkStatus.ToolTip=null;
    }
    void BackFromRethink(object sender,RoutedEventArgs e)
    {
        if(independent){Close();return;}
        CancelPerspective();ClearPerspective();
        Reading.Visibility=RethinkFooter.Visibility=RethinkScroll.Visibility=RethinkBack.Visibility=Visibility.Collapsed;
        HeaderActions.Visibility=Scroll.Visibility=AdviceFooter.Visibility=Visibility.Visible;
        Hint.Text=previousHint;
        if(Card.Visibility==Visibility.Visible){DisplayHeadline();Sky.State("ready");}
        TideMotion.Reveal(Surface);
        Scroll.ScrollToVerticalOffset(previousOffset);
    }
    void StopThinking(object sender,RoutedEventArgs e)
    {
        if(PerspectiveCard.DataContext is Perspective {canCompare:true}){
            CopyPerspective(StopRethink,e);return;
        }
        CancelPerspective();
        RethinkFailure("已停止等待。原文还在，平台可能已计入这次用量。");
    }
    void RethinkFailure(string message,bool retry=true)
    {
        ClearPerspective();
        ChangeMode.Visibility=Visibility.Collapsed;
        Reading.Visibility=Visibility.Visible;
        Hint.Text="另想一下";
        RethinkError.Text=message;
        RethinkError.Visibility=Visibility.Visible;
        RetryRethink.Visibility=When(retry);
        RethinkStatus.Text=independent?"原文已保留。":"返回可继续刚才的操作。";
    }
    public async void BeginRethink()
    {
        if(dismissed || active!=null || copying || loading || perspectiveWork!=null)return;
        bool manual=!independent && !IsSuggestion;
        if(manual){
            if(selected==null || selected.provider!=Box.Platform || model==null){
                Status.Text="请先选中当前平台的对话。";return;
            }
            if(Prefs.IsVisible && Preference.Text.Trim()!=preference){
                Status.Text="请先保存偏好，或收起偏好以放弃修改。";return;
            }
        }
        if(!InPerspective){
            previousHint=Hint.Text;
            previousOffset=Scroll.VerticalOffset;
        }
        ClearPerspective();
        var trace=deepTrace=ReviewLedger.Start(Track.另想,Box.Platform);
        nestTrace=null;
        HeaderActions.Visibility=Scroll.Visibility=AdviceFooter.Visibility=Visibility.Collapsed;
        FirstStep.Text=requestedMode=="auto"?"只看你的话，先独立想一版":ModePicker.Name(requestedMode)+" · 先只看你的话";
        Headline.Visibility=Visibility.Collapsed;Horizon.Height=39;
        Sky.State("think");TideMotion.Reveal(Surface);
        CloseButton.ToolTip="关闭并丢弃本卡。要继续等待请点收起。";
        Reading.Visibility=ParkButton.Visibility=RethinkFooter.Visibility=RethinkScroll.Visibility=RethinkBack.Visibility=
            Thinking.Visibility=StopRethink.Visibility=Visibility.Visible;
        RethinkBack.Visibility=When(!independent);
        RethinkBack.Content=Card.Visibility==Visibility.Visible?"返回建议":"返回设置";
        Hint.Text="第一步 · 独立思考";
        RethinkScroll.ScrollToHome();
        var source=Box;
        int snapshot=version;
        using var request=new CancellationTokenSource();
        perspectiveWork=request;
        bool Current()=>!dismissed && request==perspectiveWork && snapshot==version &&
            Box.Window==source.Window && Box.Platform==source.Platform && Box.Page==source.Page && Box.Text==source.Text;
        long started=Environment.TickCount64;
        var elapsed=new DispatcherTimer{Interval=TimeSpan.FromSeconds(1)};
        RethinkStatus.Text=source.Platform+" · 正在核对对话";
        elapsed.Tick+=(_,_)=>{
            if(Current())RethinkStatus.Text=$"{source.Platform}  ·  已等待 {(Environment.TickCount64-started)/1000} 秒";
        };
        elapsed.Start();
        try{
            if(!await Unchanged()){
                if(Current())RethinkFailure("对话或输入已变化，未提交。",false);
                return;
            }
            if(!Current())return;
            trace?.Mark(Step.请求);
            var result=manual
                ?await Perspective.GetAsync(Box,request.Token,selected!,
                    History.IsChecked==true && Peek.Visibility==Visibility.Visible?history:Array.Empty<Line>(),preference,mode:requestedMode)
                :await Perspective.GetAsync(Box,request.Token,mode:requestedMode);
            if(!Current())return;
            if(Has(result.error)){trace?.Mark(Step.失败);RethinkFailure(result.error!);return;}
            bool unchanged=await Unchanged();
            if(!Current())return;
            if(!unchanged){RethinkFailure("输入或对话已变化，已丢弃旧结果。",false);return;}
            trace?.Text(result.draft,result.finding);
            trace?.Mark(Step.独立版);
            ShowPerspective(result);
            if(IsVisible)trace?.Mark(Step.展示);
            if(!result.canCompare){trace?.Mark(Step.已完成);return;}
            started=Environment.TickCount64;
            var reviewed=await result.CompareAsync(Box,request.Token);
            if(!Current())return;
            if(Has(reviewed.error)){trace?.Mark(Step.失败);RethinkFailure(reviewed.error!);return;}
            unchanged=await Unchanged();
            if(!Current())return;
            if(!unchanged || reviewed.alternative!=result.alternative){
                RethinkFailure("来源或初稿已变化，已丢弃旧结果。",false);return;
            }
            trace?.Mark(Step.对照);
            ShowPerspective(reviewed);
            trace?.Mark(Step.已完成);
        }
        catch(Exception){if(!request.IsCancellationRequested)trace?.Mark(Step.失败);if(Current())RethinkFailure("这次未能取得结果，请稍后重试。原文没有改动。");}
        finally{
            trace?.Finish(request.IsCancellationRequested);
            elapsed.Stop();
            if(perspectiveWork==request)perspectiveWork=null;
        }
    }
    void IndependentScrolled(object sender,ScrollChangedEventArgs e)
    {
        ExpandDraft.Visibility=When(AlternativeScroll.ScrollableHeight>0 || double.IsInfinity(AlternativeScroll.MaxHeight));
    }
    void ExpandIndependent(object sender,RoutedEventArgs e)
    {
        bool expand=!double.IsInfinity(AlternativeScroll.MaxHeight);
        if(expand)AlternativeScroll.MaxHeight=double.PositiveInfinity;
        else AlternativeScroll.ClearValue(FrameworkElement.MaxHeightProperty);
        ExpandDraft.Content=expand?"收起全文":"展开全文";
        if(!expand)RethinkScroll.ScrollToHome();
    }
    void JumpToResult(object sender,RoutedEventArgs e)
    {
        if(AtComparison())RethinkScroll.ScrollToHome();
        else RethinkScroll.ScrollToVerticalOffset(CurrentCard.TranslatePoint(new Point(),(UIElement)RethinkScroll.Content).Y);
    }
    bool AtComparison()=>RethinkScroll.VerticalOffset>1 &&
        (RethinkScroll.ScrollableHeight-RethinkScroll.VerticalOffset<2 ||
         CurrentCard.TranslatePoint(new Point(),RethinkScroll).Y<8);
    void UpdateJump(object sender,ScrollChangedEventArgs e)
    {
        if(!ReferenceEquals(e.OriginalSource,RethinkScroll) || Conclusion.Visibility!=Visibility.Visible)return;
        JumpToAnswer.Visibility=When(CurrentCard.Visibility==Visibility.Visible && ReplyQuote.Visibility==Visibility.Visible &&
            RethinkScroll.ScrollableHeight>1);
        JumpToAnswer.Content=AtComparison()?"回到开头":"看对照";
    }
    void ShowPerspective(Perspective result)
    {
        bool waiting=result.canCompare;
        bool compared=!waiting && result.verdict is not ("仅独立版" or "对照未完成" or "");
        Thinking.Visibility=Visibility.Collapsed;
        StopRethink.Content="停止对照";
        StopRethink.ToolTip="停止后核对来源并保留独立版。已发出的请求可能已计费。";
        StopRethink.Visibility=ComparingPanel.Visibility=When(waiting);
        Hint.Text=waiting?"第二步 · 对照中":Has(result.verdict)?result.verdict:"仅独立版";
        // The top part is pinned to the first result. Do not reset its scroll or expansion.
        if(PerspectiveCard.DataContext==null){
            AlternativeCard.DataContext=TargetText.DataContext=CounterBand.DataContext=result;
            CounterBand.Visibility=When(Has(result.counter));
            AlternativeCard.Visibility=When(Has(result.alternative));
            TargetLabel.Visibility=TargetText.Visibility=When(Has(result.goal));
            AlternativeScroll.ScrollToHome();
            RethinkScroll.ScrollToHome();
        }
        Sky.State(waiting?"compare":!compared||result.verdict=="无法直接对照"?"ready":
            result.verdict is "方向一致" or "可以结合"?"join":"split");
        CompareSketch.Set(waiting?null:result.sketch);
        AppendNext.Visibility=When(!waiting&&Has(result.draft)&&Box.Page!=null);
        PerspectiveCard.DataContext=result;
        PerspectiveCard.Visibility=Visibility.Visible;
        if(!waiting && Has(result.counter))CounterBand.DataContext=result;
        SharedRisk.Visibility=When(!waiting && Has(result.blindspot));
        Pages.Visibility=ChangeMode.Visibility=When(!waiting);
        PlanTab.Content=Has(result.blindspot)?"方案 · 盲点":"看方案";
        CurrentLabel.Text=compared?"当前 AI 的方案":"你提出的做法";
        CurrentCard.Visibility=When(!waiting && Has(result.current));
        FindingBand.Visibility=When(!waiting && Has(result.finding));
        bool warning=result.kind is "drift" or "blindspot";
        FindingBand.BorderBrush=warning?Brushes.Peru:(Brush)FindResource("Sea");
        FindingText.Foreground=warning?(Brush)FindResource("DeletedInk"):(Brush)FindResource("Ink");
        TestRow.Visibility=When(!waiting && Has(result.test));
        UserQuote.Visibility=When(Has(result.origin));
        ReplyQuote.Visibility=When(compared && Has(result.evidence));
        Quotes.Visibility=When(!waiting && (Has(result.origin) || Has(result.evidence)));
        Quotes.IsExpanded=compared && warning;
        FollowUpCard.Visibility=CopyFollowUp.Visibility=When(!waiting && Has(result.draft));
        CopyAlternative.Visibility=When(Has(result.alternative));
        CopyAlternative.ToolTip=waiting?"停止对照，核对来源后复制独立版":"核对来源后只复制独立版，不代发";
        CopyAlternative.IsEnabled=CopyFollowUp.IsEnabled=true;
        RethinkStatus.Text=waiting?Box.Platform+"  ·  已等待 0 秒":
            string.Join(Environment.NewLine,(result.scope??"").Split(" · ",2));
        RethinkStatus.ToolTip=result.scope;
        if(!waiting && Has(result.comparison)){
            ComparisonText.Text=result.comparison;
            ComparisonText.ToolTip=result.comparison;
            JumpToAnswer.Visibility=When(compared && RethinkScroll.ScrollableHeight>1);
            JumpToAnswer.Content=AtComparison()?"回到开头":"看对照";
            Conclusion.Visibility=Visibility.Visible;
            if(SystemParameters.ClientAreaAnimation)
                Conclusion.BeginAnimation(OpacityProperty,new System.Windows.Media.Animation.DoubleAnimation(
                    0,1,TimeSpan.FromMilliseconds(180)){FillBehavior=System.Windows.Media.Animation.FillBehavior.Stop});
        }
    }
    async void CopyPerspective(object sender,RoutedEventArgs e)
    {
        if(PerspectiveCard.DataContext is not Perspective result)return;
        bool retainOnly=sender==StopRethink;
        if(!retainOnly && !MayCopy)return;
        bool interrupt=ComparingPanel.Visibility==Visibility.Visible;
        if(!interrupt && (perspectiveWork!=null || retainOnly))return;
        string value=sender is Button {Tag:string extra}?extra:sender==CopyAlternative?result.alternative:result.draft;
        if(!retainOnly && !Has(value))return;
        if(interrupt){
            CancelPerspective();
            StopRethink.Visibility=ComparingPanel.Visibility=Visibility.Collapsed;
            Hint.Text="正在核对独立版";
        }
        var source=Box;
        int snapshot=version;
        using var request=new CancellationTokenSource();
        perspectiveWork=request;
        bool Current()=>!dismissed && request==perspectiveWork && snapshot==version && IsSame(source) &&
            source.Text==Box.Text && ReferenceEquals(PerspectiveCard.DataContext,result);
        copyPending=true;ParkButton.IsEnabled=false;
        CopyAlternative.IsEnabled=CopyFollowUp.IsEnabled=false;
        if(AskTab.IsChecked==true || NestTab.IsChecked==true)ToolStatus.Text="正在核对原对话…";else RethinkStatus.Text="正在核对原对话…";
        try{
            bool valid=await result.StillCurrentAsync(source,request.Token,strict:true) && Current() && await Unchanged();
            if(!Current())return;
            if(!valid){RethinkFailure("无法确认是同一轮对话，已丢弃结果。请再次另想。");return;}
            if(interrupt){
                ShowPerspective(result with {
                    canCompare=false,verdict="仅独立版",comparison="已停止对照，保留最初写好的独立版。"
                });
                if(retainOnly)return;
            }
            if(!MayCopy)return;
            var copyTrace=sender==NestCopy?nestTrace:sender is Button {DataContext:RunTrace replyTrace}?replyTrace:deepTrace;
            try{Clipboard.SetText(value);}
            catch{copyTrace?.Mark(Step.操作失败);if(AskTab.IsChecked==true || NestTab.IsChecked==true)ToolStatus.Text="剪贴板正忙，请重试。";else RethinkStatus.Text="剪贴板正忙，请重试。";return;}
            copyTrace?.Mark(Step.复制);
            if(sender==NestCopy){ToolStatus.Text="本层建议已复制，未发送。";return;}
            if(sender==CopyAlternative || sender==CopyFollowUp)result.RecordCopy();
            Dismiss(sender,e);
        }
        catch{if(Current())RethinkFailure("无法核对原对话，已丢弃这次结果。");}
        finally{
            copyPending=false;ParkButton.IsEnabled=true;
            if(Current())CopyAlternative.IsEnabled=CopyFollowUp.IsEnabled=true;
            if(perspectiveWork==request)perspectiveWork=null;
        }
    }
    void Keys(object sender,KeyEventArgs e)
    {
        if(Confirming||Inserting){if(!Inserting&&e.Key==Key.Escape)Close();e.Handled=true;return;}
        if(InPerspective){
            if(e.Key==Key.Escape && ModeOpen){picker.Close();e.Handled=true;return;}
            if(e.Key==Key.Escape && PlanTab.IsChecked!=true){
                if(!ThinkingNow)Page(PlanTab);e.Handled=true;return;
            }
            if(e.Key==Key.Enter && Keyboard.Modifiers==ModifierKeys.Control && AskTab.IsChecked==true){
                e.Handled=true;AskMore(sender,e);return;
            }
            if(e.Key==Key.Escape && !independent){e.Handled=true;BackFromRethink(sender,e);return;}
            if(e.Key==Key.Enter && Keyboard.Modifiers==ModifierKeys.Control){e.Handled=true;return;}
        }
        if(e.Key==Key.Enter && Keyboard.Modifiers==ModifierKeys.Control){e.Handled=true;if(active==null && Card.Visibility!=Visibility.Visible)Start(Review,e);}
        if(e.Key==Key.Escape){Dismiss(sender,e);}
    }
    void Help(object sender,RoutedEventArgs e)
    {
        HelpOpen=true;
        try { MessageBox.Show(this,"另想只请当前对话所属平台的模型复核。Codex 对话使用 Codex，AGY 对话使用 AGY。请仅用于获准提交给该平台的内容，草稿、偏好及启用的前文会发给对应平台，占用平台额度。请勿输入凭据和私密账本。\n\n平时会自动选角度，有重要发现时短暂显示，移入正文就能展开。答后会参考最初目标、上次风险、未验证前提和暂缓的思路，识别目标漂移、AI 迎合与完成度验证缺口，有新证据时复核改判。默认在本机加密记录复核阶段、用时、判断类别和交互结果，保留 30 天内最近 2000 轮。托盘「自动评分表」可暂停或清除，不存草稿、答复或录音。没有关键发现就不打断。想深入时点「另想一下」，先只看你的话写出独立版，再和已授权的 AI 回答对照。每次最多使用两次平台额度。对照中可以提前停止，核对来源后保留独立版。复制前也会核对当前对话。深入思考结束后可临时换思路，点击收起会在后台继续。卡内每次追问或生成推演各用一次额度，点击推演中的选项不再请求模型。右侧入口和实时卡沿用实时前文设置，手动页只附勾选的近期问答。\n\n开启答后独立建议和对应平台实时前文后，Codex 与 AGY 均可在前台对话刚答完或打开最近 20 分钟内已答完的对话时，空框下独立看一次。有新发现才显示追问，开始输入即收起。3 分钟内可结合这条意见复核新稿。占用平台额度，可在托盘单独关闭答后独立建议。\n\nCodex 可从托盘开启边写边预判。中文长句成段后，可能在打字中提前提交一次已写文字。继续往后写，停笔时模型会按最新全文修正初判。删改前文、换对话或失焦会丢弃初判。可能多用额度，可在托盘关闭，恢复停笔后再复核。\n\n开启前文后，Codex 附当前对话的用户正文与正式答复，过长或过滤后显示前文节选。启用 AGY 后，平台和 CLI 可能保留记录。最近 3 个对话复用本地前文缓存。\n\n收起自动建议后，原文未变时，3 分钟内点右侧入口可再看。切换对话或离开窗口会清除。选择「只提醒」不自动展开，仍使用平台额度。托盘选项会保存在本机，暂停只在本次生效。手动复核只附你勾选预览的近期问答。点山水查看现有建议。高级复核与偏好在托盘中，也可按 Ctrl + Alt + J。示意图可拖动或点击切换。只有点「采纳」才会尝试追加文字，原框未变时可在 15 秒内撤回。另想不会代发。","另想"); }
        finally { HelpOpen=false; }
    }
}

static class TextHistory
{
    public static void ClearUndo(this TextBox box){box.IsUndoEnabled=false;box.IsUndoEnabled=true;}
}
