using System;
using System.IO;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Interop;
using System.Windows.Threading;
using System.Runtime.InteropServices;
using Forms=System.Windows.Forms;

namespace SecondLook;

public partial class App : Application
{
    [DllImport("user32.dll")] static extern bool RegisterHotKey(IntPtr window,int id,uint mods,uint key);
    [DllImport("user32.dll")] static extern bool UnregisterHotKey(IntPtr window,int id);
    readonly DispatcherTimer timer=new(){Interval=TimeSpan.FromMilliseconds(200)};
    MainWindow? panel;
    MainWindow? parked;
    long parkedAt;
    internal bool IsParked(MainWindow window)=>parked==window;
    internal bool IsParkedSource(Anchor source)=>parked?.IsSame(source)==true && parked.Box.Text==source.Text;
    static bool SamePage(Anchor a,Anchor b)=>a.Page!=null && a.Page==b.Page &&
        a.Window==b.Window && a.Platform==b.Platform;
    void Forget(){
        var old=parked;parked=null;
        old?.Close();
        nudge?.SetRecall(null);
    }
    void Park(MainWindow window){
        if(window!=panel || !window.InPerspective)return;
        Forget();
        parked=window;panel=null;parkedAt=Environment.TickCount64;
        window.Hide();missingSince=0;
        live.Reset();
    }
    static string RecallLabel(MainWindow window){
        if(window.HasPerspectiveError)return "查看提示";
        var card=window.Displayed;
        if(window.ThinkingNow)return card?.canCompare==true?"独立版已好":"另想中";
        if(card==null)return "继续另想";
        if(!string.IsNullOrWhiteSpace(card.blindspot))return "有共同盲点";
        return card.verdict.Length>0?card.verdict:"另想好了";
    }
    async Task<bool> Recall(Anchor box){
        var window=parked;
        if(window==null || !SamePage(window.Box,box))return false;
        var result=window.Displayed;
        bool valid=window.Box.Text==box.Text && (result!=null
            ?await result.ReattachAsync(box,CancellationToken.None)
            :window.IsSame(box));
        if(paused || window!=parked || panel!=null || NativeBox.GetForegroundWindow()!=box.Window)return true;
        // The independent card may have completed while the signature was checked.
        if(window.Displayed!=result)return await Recall(box);
        if(!valid){Forget();nudge!.Hide();return true;}
        parked=null;panel=window;missingSince=0;
        window.Rebind(box);
        nudge!.Hide();nudge.SetRecall(null);
        Nudge.Place(window,box);
        window.Reopened();
        return true;
    }

    Nudge? nudge;
    Forms.NotifyIcon? tray;
    bool busy,paused;
    readonly LiveFlow live=new();
    Forms.ToolStripMenuItem? autoItem;
    bool automatic,quiet,opening;
    long missingSince,chipActivatedAt;
    Forms.ToolStripMenuItem? quietItem;
    static readonly string OptionsFile=Path.Combine(Community.Data,"options.json");
    record Options(int Consent,bool Automatic,bool Quiet,bool Early,bool After,bool CodexContext,bool AgyContext,bool Agy,bool SkipDraft,bool Reduce);
    bool LoadOptions()
    {
        try{
            if(File.Exists(OptionsFile) && JsonSerializer.Deserialize<Options>(File.ReadAllBytes(OptionsFile)) is { Consent:2 } o){
                (automatic,quiet,live.EarlyReview,live.AfterAnswer,live.CodexContext,live.AgyContext,Community.Agy)=
                    (o.Automatic,o.Quiet,o.Early,o.After,o.CodexContext,o.AgyContext && o.Agy,o.Agy);
                live.SkipDraft=o.SkipDraft;live.ReduceDrafts=o.Reduce;
                return true;
            }
        }catch{}
        var start=new Welcome();
        if(start.ShowDialog()!=true)return false;
        // A new grant must never inherit optional features from an earlier one.
        try{ResetOptionalGrants();}
        catch{
            MessageBox.Show("无法重置可选功能授权。请检查本机设置目录权限后重试。","另想");
            return false;
        }
        automatic=start.Automatic;
        Community.Agy=start.Experimental.IsChecked==true;
        live.CodexContext=automatic && start.History.IsChecked==true;
        live.EarlyReview=live.AfterAnswer=live.AgyContext=false;
        return SaveOptions();
    }
    static void ResetOptionalGrants()
    {
        foreach(var file in new[]{"direct-idea.enabled","follow-voice.enabled"})
            try{File.Delete(Path.Combine(Community.Data,file));}
            catch(DirectoryNotFoundException){}
    }
    bool SaveOptions()
    {
        var temp=OptionsFile+".tmp";
        try{
            Directory.CreateDirectory(Path.GetDirectoryName(OptionsFile)!);
            File.WriteAllBytes(temp,JsonSerializer.SerializeToUtf8Bytes(
                new Options(2,automatic,quiet,live.EarlyReview,live.AfterAnswer,live.CodexContext,live.AgyContext,Community.Agy,live.SkipDraft,live.ReduceDrafts)));
            File.Move(temp,OptionsFile,true);
            return true;
        }catch{
            MessageBox.Show("无法保存设置。请检查本地应用数据目录的写入权限。下次启动仍沿用原设置。","另想");
            return false;
        }
    }
    internal void ClearTrialHistory()=>live.Reset(stopClient:true);
    public bool Quiet=>quiet;
    public void SetQuiet(bool value)
    {
        quiet=value;
        if(quietItem!=null)quietItem.Checked=value;
        SaveOptions();
    }
    public bool Automatic=>automatic;
    internal bool IncludePerspectiveContext(string platform)=>
        automatic && !paused && (platform=="Codex"?live.CodexContext:platform=="AGY" && live.AgyContext);
    public void SetAutomatic(bool enabled)
    {
        Forget();automatic=enabled;SaveOptions();
        if(autoItem!=null)autoItem.Checked=enabled;
        live.ResetFor(StopReason.设置变化,!enabled);
        nudge?.Hide();
        if(panel?.IsSuggestion==true)panel.Close();
    }
    // An overlay and its hotkey belong to one interactive desktop.
    [DllImport("kernel32.dll")] static extern uint GetCurrentThreadId();
    [DllImport("user32.dll")] static extern IntPtr GetThreadDesktop(uint threadId);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    static extern bool GetUserObjectInformation(IntPtr obj,int index,System.Text.StringBuilder name,int bytes,out int needed);
    Mutex? single;
    IntPtr handle;

    protected override void OnStartup(StartupEventArgs e)
    {
        base.OnStartup(e);
        var mutex=@"Local\SecondLook.Overlay";
        var desktop=new System.Text.StringBuilder(260);
        if(GetUserObjectInformation(GetThreadDesktop(GetCurrentThreadId()),2,desktop,520,out _) &&
           !desktop.ToString().Equals("Default",StringComparison.OrdinalIgnoreCase))
            mutex+="."+desktop.ToString();
        single=new Mutex(true,mutex,out bool created);
        if(!created){MessageBox.Show("另想已在运行。请从系统托盘打开，切换版本前先退出旧版。","另想");Shutdown();return;}
        if(!LoadOptions()){Shutdown();return;}
        nudge=new Nudge();
        handle=new WindowInteropHelper(nudge).EnsureHandle();
        HwndSource.FromHwnd(handle).AddHook(Hotkey);
        var key=RegisterHotKey(handle,1,0x4003,0x4A);
        tray=new Forms.NotifyIcon{Icon=System.Drawing.SystemIcons.Information,Text=key?"另想  ·  Ctrl Alt J 高级复核与偏好，右键设置":"另想  ·  右键设置实时建议",Visible=true};

        if(desktop.ToString().Equals("Default",StringComparison.OrdinalIgnoreCase))
            ReviewLedger.Current=new ReviewLedger(Path.GetDirectoryName(OptionsFile)!);
        live.Rhythm=new UsageRhythm(Path.GetDirectoryName(OptionsFile)!);
        var menu=new Forms.ContextMenuStrip();
        autoItem=new Forms.ToolStripMenuItem("实时建议 · 使用平台额度"){Checked=automatic,CheckOnClick=true};
        autoItem.Click+=(_,_)=>SetAutomatic(autoItem.Checked);
        menu.Items.Add(autoItem);
        quietItem=new Forms.ToolStripMenuItem("只提醒，不自动展开"){Checked=quiet,CheckOnClick=true,
            ToolTipText="实时复核仍会使用平台额度，收到建议后点击右侧入口查看。"};
        quietItem.Click+=(_,_)=>SetQuiet(quietItem.Checked);
        menu.Items.Add(quietItem);
        var advanced=menu.Items.Add("高级复核与对话偏好"+(key?"    Ctrl+Alt+J":""));
        advanced.Click+=(_,_)=>AdvancedFromTray();
        menu.Items.Add(new Forms.ToolStripSeparator());
        var early=new Forms.ToolStripMenuItem("Codex 边写边预判（可能多用额度）"){Checked=live.EarlyReview,CheckOnClick=true};
        early.Click+=(_,_)=>{
            live.ResetFor(StopReason.设置变化);live.EarlyReview=early.Checked;SaveOptions();
            if(panel?.IsSuggestion==true)panel.Close();
            nudge.Hide();
        };
        var skip=new Forms.ToolStripMenuItem("跳过草稿自动复核"){Checked=live.SkipDraft,CheckOnClick=true,
            ToolTipText="输入时不自动把草稿交给模型，发出前不会自动提醒。答后建议仍需启用下方的答后和对应平台前文开关，仍会使用额度。"};
        var reduce=new Forms.ToolStripMenuItem("验收讨论 · 按表现少查一次"){Checked=live.ReduceDrafts,CheckOnClick=true,
            ToolTipText="同一对话两次独立补齐后，下一次同类讨论只查答复，随后恢复。仅在自动学习、答后建议和对应平台前文开启时有效。"};
        reduce.Click+=(_,_)=>{
            live.Reset(stopClient:true);
            live.ReduceDrafts=reduce.Checked;SaveOptions();
            if(panel?.IsSuggestion==true)panel.Close();
            nudge.Hide();
        };
        early.Enabled=!live.SkipDraft;
        skip.Click+=(_,_)=>{
            live.Reset(stopClient:true);
            live.SkipDraft=skip.Checked;early.Enabled=!live.SkipDraft;reduce.Enabled=!live.SkipDraft && live.AfterAnswer;SaveOptions();
            if(panel?.IsSuggestion==true)panel.Close();
            nudge.Hide();
        };
        reduce.Enabled=!live.SkipDraft && live.AfterAnswer;
        menu.Items.Add(reduce);
        menu.Items.Add(skip);
        menu.Items.Add(early);
        var after=new Forms.ToolStripMenuItem("答后独立建议（空框时使用额度）"){Checked=live.AfterAnswer,CheckOnClick=true};
        after.Click+=(_,_)=>{
            live.Reset(stopClient:true);live.AfterAnswer=after.Checked;reduce.Enabled=!live.SkipDraft && live.AfterAnswer;SaveOptions();
            if(panel?.IsSuggestion==true)panel.Close();
            nudge.Hide();
        };
        menu.Items.Add(after);
        var codexContext=new Forms.ToolStripMenuItem("Codex 实时建议附带当前对话"){Checked=live.CodexContext,CheckOnClick=true};
        var agyContext=new Forms.ToolStripMenuItem("AGY 实时建议附带当前对话（可能另存记录）"){Checked=live.AgyContext,CheckOnClick=true};
        void ContextChanged(object? sender,EventArgs args)
        {
            live.Reset(stopClient:true);
            Forget();live.CodexContext=codexContext.Checked;
            live.AgyContext=agyContext.Checked;SaveOptions();
            if(panel?.IsSuggestion==true)panel.Close();
            nudge.Hide();
        }
        codexContext.Click+=ContextChanged;
        agyContext.Click+=ContextChanged;
        menu.Items.Add(codexContext);
        if(Community.Agy)menu.Items.Add(agyContext);
        AddPulseSwitch(menu);
        AddVoiceSwitch(menu);
        menu.Items.Add("本次实时复核统计",null,(_,_)=>Forms.MessageBox.Show(voice.Summary+live.Summary,
            "另想 · 本次运行",Forms.MessageBoxButtons.OK,Forms.MessageBoxIcon.Information));
        if(ReviewLedger.Current is {} book){
            book.Begin(Track.运行,"local")?.Mark(Step.启动);
            ScoreWindow? report=null;
            menu.Items.Add("自动评分表…",null,(_,_)=>{
                if(report!=null){report.Activate();return;}
                report=new ScoreWindow(book);
                report.Closed+=(_,_)=>report=null;
                report.Show();
            });
            var cleanup=new DispatcherTimer{Interval=TimeSpan.FromHours(1)};
            cleanup.Tick+=(_,_)=>book.Prune();
            cleanup.Start();
        }
        menu.Items.Add("本机使用节奏…",null,(_,_)=>ShowRhythm());
        menu.Items.Add(new Forms.ToolStripSeparator());
        var pause=menu.Items.Add("暂停");
        pause.Click+=(_,_)=>{live.ResetFor(StopReason.暂停,true);Forget();paused=!paused;ReviewLedger.Start(Track.运行,"local")?.Mark(paused?Step.暂停:Step.恢复);pause.Text=paused?"恢复":"暂停";panel?.Close();nudge.Hide();};
        menu.Items.Add("撤销授权并退出",null,(_,_)=>{
            paused=true;timer.Stop();EndVoice();live.Reset(stopClient:true);Forget();panel?.Close();nudge.Hide();
            try{File.Delete(OptionsFile);ResetOptionalGrants();}
            catch{MessageBox.Show("无法移除授权设置。再次使用前请手动删除 "+OptionsFile,"另想");}
            Shutdown();
        });
        menu.Items.Add("退出另想",null,(_,_)=>Shutdown());
        tray.ContextMenuStrip=menu;
        nudge.Asked+=()=>OpenPanel(false);
        nudge.RethinkRequested+=()=>OpenPanel(false,true);
        nudge.Stopped+=live.StopCurrent;
        nudge.IdeaDismissed+=live.DropPulse;
        live.Expired+=()=>{if(panel?.IsInsight==true)panel.RetireAdvice();};
        live.DraftExpired+=()=>{
            if(panel is {IsSuggestion:true,InPerspective:false} stale)stale.RetireAdvice();
        };
        live.Ready+=(box,model,advice)=>{
            if(!voice.Active && panel==null && !opening && automatic && !paused && !quiet && !Nudge.CoversReader(box) &&
               NativeBox.GetForegroundWindow()==box.Window && live.Find(box) is {} result)
                ShowPanel(box,result,brief:true);
        };
        timer.Tick+=Tick;timer.Start();
    }

    async void AdvancedFromTray(){
        if(paused||panel!=null||opening||nudge?.DockedTo is not {} dock){
            tray?.ShowBalloonTip(3400,"另想",paused?"先从托盘恢复另想。":
                panel!=null?"请先收起当前卡片。":"回到对话后可按 Ctrl + Alt + J。",Forms.ToolTipIcon.Info);
            return;
        }
        // Let the tray release focus. Do not activate another window or
        // carry this request across to an unrelated chat.
        for(int i=0;i<16;i++){
            await Task.Delay(50);
            if(paused||opening||panel!=null)return;
            if(NativeBox.GetForegroundWindow()!=dock.Window)continue;
            var now=await Task.Run(()=>NativeBox.Inspect(dock.Window,false,true,false));
            if(now==null||now.Key!=dock.Key||now.Platform!=dock.Platform||
               (dock.Page!=null&&dock.Page!=now.Page)||NativeBox.GetForegroundWindow()!=dock.Window)break;
            if(panel==null)OpenPanel(true);
            return;
        }
        tray?.ShowBalloonTip(3400,"另想","请在要核对的对话中按 Ctrl + Alt + J。",Forms.ToolTipIcon.Info);
    }

    IntPtr Hotkey(IntPtr hwnd,int msg,IntPtr w,IntPtr l,ref bool handled)
    {
        if(msg==0x312 && w==(IntPtr)1){handled=true;OpenPanel(true);}
        return IntPtr.Zero;
    }
    async void OpenPanel(bool manual,bool rethink=false,string? mode=null)
    {
        if(paused || opening || voice.Active || nudge==null || (!manual && !rethink && live.Waiting))return;
        if(panel!=null){panel.Close();return;}
        opening=true;
        try{
            var hwnd=NativeBox.GetForegroundWindow();
            var dock=nudge.IsVisible?nudge.DockedTo:null;
            // Accessibility invocation can activate even a non-activating tool
            // window. Yield focus naturally, never force another app forward.
            if(hwnd==handle && dock!=null){
                nudge.Hide();
                for(int i=0;i<10 && (hwnd==handle || hwnd==IntPtr.Zero);i++){
                    await Task.Delay(25);
                    hwnd=NativeBox.GetForegroundWindow();
                }
                if(hwnd!=dock.Window)return;
            }
            if(!manual && dock!=null && hwnd!=dock.Window)return;
            var box=await Task.Run(()=>NativeBox.Inspect(hwnd,true,true)
                ?? NativeBox.Inspect(hwnd,true,true,false));
            if(!manual && dock!=null && (box==null || box.Key!=dock.Key ||
                box.Platform!=dock.Platform || (dock.Page!=null && box.Page!=dock.Page)))return;
            if(box==null || paused || panel!=null || NativeBox.GetForegroundWindow()!=hwnd)return;
            if(!manual && mode==null && nudge.HasRecall){
                if(!await Recall(box))nudge.Glance("内容已更新");
                return;
            }
            var result=manual || rethink?null:live.Find(box);
            if(!manual && result==null){
                // Looking at the orb never starts a billable request or resets
                // a draft being watched. A deliberate rethink is separate.
                if(!rethink){
                    nudge.Glance(string.IsNullOrWhiteSpace(box.Text)?"等你开写":
                        live.State=="原话就好"?"原话就好":"暂无新建议");
                    return;
                }
                if(string.IsNullOrWhiteSpace(box.Page)){nudge.Glance("请展开侧栏");return;}
                if(string.IsNullOrWhiteSpace(box.Text)&&!IncludePerspectiveContext(box.Platform)){
                    nudge.Glance("先写点想法");return;
                }
            }
            if(rethink && parked!=null && SamePage(parked.Box,box))Forget();
            if(result!=null){
                if(!await live.Verify(box,result)){nudge.Glance("建议已过期");return;}
                var fresh=await Task.Run(()=>NativeBox.Inspect(hwnd,true,true,false,box));
                if(fresh==null || paused || panel!=null || NativeBox.GetForegroundWindow()!=hwnd ||
                    !ReferenceEquals(live.Find(fresh),result))return;
                box=fresh;
            }else live.ResetFor(StopReason.打开面板);
            ShowPanel(box,result,rethink,mode??"auto",advanced:manual);
        }finally{opening=false;}
    }
    void ShowPanel(Anchor box,LiveFlow.Result? result,bool rethink=false,string mode="auto",bool brief=false,bool advanced=false)
    {
        if(!advanced && result==null && !rethink)return;
        missingSince=0;
        nudge!.Hide();
        var current=panel=new MainWindow(box,rethink,mode);
        current.ParkRequested+=()=>Park(current);
        if(result!=null){
            current.ReviewTrace=result.Trace;
            current.SuggestionDismissed+=()=>{result.Trace?.Mark(Step.关闭);live.Snooze(result);};
            current.SuggestionCopied+=()=>live.Copied(result);
            current.DraftConfirmed+=live.Adopted;
            current.VerifySource=()=>live.Verify(current.Box,result,true);
            current.ShowAdvice(result.Model,result.Card);
            if(result.Card.method=="outcome")current.BindPractice(result.Thread.profileKey);
            current.ContentRendered+=(_,_)=>{
                if(current==panel && current.IsVisible){
                    result.Trace?.Mark(Step.展示);
                    if(!brief)result.Trace?.Mark(Step.展开);
                }
                live.Opened(result);
                if(current==panel && current.IsVisible)live.RhythmVisible(result,!brief);
            };
            current.BriefExpanded+=()=>{
                if(current==panel && current.IsVisible)result.Trace?.Mark(Step.展开);
                if(current==panel && current.IsVisible)live.RhythmVisible(result,true);
            };
            if(result.Edit!=null)current.RestoreEdit(result.Edit);
            else if(brief)current.ShowBrief(result.Card);
        }
        current.Released+=()=>{
            if(parked==current){parked=null;return;}
            if(panel!=current)return;
            panel=null;
            if(result==null)live.Reset();
            else if(ReferenceEquals(live.Find(current.Box),result))result.Edit=current.EditedText;
        };
        Nudge.Place(current,box);
    }
    void MissingSource(MainWindow current)
    {
        // Hide immediately. A transient OS focus switch or a single failed
        // UIA read need not destroy an in-flight independent comparison.
        if(current.InPerspective){
            if(current.IsVisible)current.Hide();
            if(missingSince==0)missingSince=Environment.TickCount64;
            if(Environment.TickCount64-missingSince<1800)return;
            Park(current);return;
        }
        current.Close();
        live.Reset();
    }
    async void Tick(object? sender,EventArgs e)
    {
        if(paused || busy || opening || voice.Active || nudge==null || panel?.ModeOpen==true)return;
        if(parked!=null && Environment.TickCount64-parkedAt>600000)Forget();
        busy=true;
        try{
            var hwnd=NativeBox.GetForegroundWindow();
            if(hwnd==handle && nudge.IsVisible){
                if(chipActivatedAt==0)chipActivatedAt=Environment.TickCount64;
                if(Environment.TickCount64-chipActivatedAt>800)nudge.Hide();
                return;
            }
            chipActivatedAt=0;
            live.Expire();
            var current=panel;
            if(current!=null)
            {
                if(current.Inserting)return;
                if(current.Confirming){
                    await current.CheckReceipt(hwnd);return;
                }
                if(current.FoldDue){current.Close();return;}
                if(current.HelpOpen || current.IsActive)return;
                if(hwnd!=current.Box.Window){MissingSource(current);return;}
                var insight=current.IsInsight;
                var prior=current.Box.Page==null?null:current.Box;
                var box=await Task.Run(()=>NativeBox.Inspect(hwnd,true,true,true,prior)
                    ?? NativeBox.Inspect(hwnd,true,true,false,prior)
                    ?? (prior==null?null:NativeBox.Inspect(hwnd,false,true,false)));
                if(current!=panel || paused || current.IsActive || current.Inserting || current.Confirming)return;
                if(box==null || (prior!=null && box.Page==null) || NativeBox.GetForegroundWindow()!=hwnd)
                {MissingSource(current);return;}
                if(!current.IsSame(box)){
                    if(current.InPerspective){Park(current);return;}
                    current.Close();live.ResetFor(StopReason.绑定变化);return;
                }
                if(box.Text==null){MissingSource(current);return;}
                missingSince=0;
                if(current.IsSuggestion && current.Box.Text!=box!.Text)
                {
                    current.Close();
                    if(automatic && live.IsHere(box))live.Observe(box);
                    return;
                }
                if(insight && automatic && box!=null)live.Observe(box);
                if(panel!=current)return;
                current.UpdateInput(box!);
                if(panel==current && (current.IsVisible || current.InPerspective))
                    Nudge.Place(current,box!);
                return;
            }
            bool enabled=automatic;
            if(parked is {} pending && pending.Box.Window==hwnd){
                var here=await Task.Run(()=>{
                    var location=NativeBox.Inspect(hwnd,false,true,false);
                    return location!=null && SamePage(pending.Box,location)
                        ?NativeBox.Inspect(hwnd,true,true,false,location):null;
                });
                if(parked!=pending || panel!=null || opening || paused || NativeBox.GetForegroundWindow()!=hwnd)return;
                if(here?.Text!=null && SamePage(pending.Box,here)){
                    if(here.Text==pending.Box.Text){
                        nudge.SetStatus(enabled?"另想":"手动建议",null,0,enabled);
                        nudge.SetRecall(RecallLabel(pending));
                        Nudge.Place(nudge,here);
                        return;
                    }
                    Forget();
                }
            }
            nudge.SetRecall(null);
            var expected=enabled?live.Expected:null;
            var watching=enabled && live.WatchEnabled;
            // Keep an entry while reading the conversation. Locating a visible
            // composer alone never authorizes a draft review.
            var (anchor,visible)=await Task.Run(()=>{
                var eligible=NativeBox.Inspect(hwnd,expected!=null,enabled,true,expected)
                    ?? (watching?NativeBox.Empty(hwnd,expected):null);
                if(eligible!=null)return (eligible,(Anchor?)null);
                return ((Anchor?)null,NativeBox.Inspect(hwnd,false,false,false));
            });
            if(panel!=null || opening || voice.Active)return;
            if(paused || enabled!=automatic || NativeBox.GetForegroundWindow()!=hwnd)
            {live.ResetFor(paused||enabled!=automatic?StopReason.设置变化:StopReason.窗口变化);nudge.Hide();return;}
            if(anchor==null){
                live.ResetFor(expected!=null && hwnd!=expected.Window?StopReason.窗口变化:StopReason.输入源失效);
                if(visible==null){nudge.Hide();return;}
                nudge.SetStatus(enabled?"另想":"手动建议",null,0,enabled);
                Nudge.Place(nudge,visible);
                return;
            }
            if(enabled)
            {
                await live.Bind(anchor);
                if(panel!=null || opening || voice.Active || paused || !automatic || NativeBox.GetForegroundWindow()!=hwnd)return;
                if(live.Eligible && expected==null && anchor.Text==null)
                {
                    anchor=await Task.Run(()=>NativeBox.Inspect(hwnd,true,true,true,anchor));
                    if(anchor==null || paused || panel!=null || voice.Active || !automatic){live.Reset();return;}
                }
                live.Observe(anchor);
            }
            if(panel!=null || opening || paused)return;
            if(enabled && live.PulseFor(anchor) is string idea){
                if(NativeBox.GetForegroundWindow()!=anchor.Window){live.ResetFor(StopReason.窗口变化);nudge.Hide();return;}
                nudge.ShowIdea(idea);
                Nudge.Place(nudge,anchor);
                if(nudge.IsVisible)live.PulseShown();
                return;
            }
            // Idle and completed reviews collapse to the same right-side entry.
            nudge.SetStatus(enabled?(live.Caption=="实时建议"?"另想 · 就绪":live.Caption):"手动建议",
                enabled?live.Detail:null,live.Seconds,enabled,live.Waiting);
            Nudge.Place(nudge,anchor);
            if(enabled && anchor.Text=="" && nudge.IsVisible &&
               NativeBox.GetForegroundWindow()==anchor.Window)
                live.RhythmDocked();
        }catch{ReviewLedger.Current?.Issue("local",Step.窗口轮询异常);live.Reset();nudge.Hide();}finally{busy=false;}
    }
    protected override void OnExit(ExitEventArgs e)
    {
        voiceTimer.Stop();voice.Stop();
        timer.Stop();parked=null;live.ResetFor(StopReason.退出,true);tray?.Dispose();
        if(handle!=IntPtr.Zero)UnregisterHotKey(handle,1);
        ReviewLedger.Start(Track.运行,"local")?.Mark(Step.退出);
        ReviewLedger.Current?.Pending.Wait(1500);
        single?.Dispose();
        base.OnExit(e);
    }
}
