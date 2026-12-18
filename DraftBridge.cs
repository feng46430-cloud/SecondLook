using System;
using System.Windows;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Threading;
using System.Threading;
using System.Threading.Tasks;
using System.Runtime.InteropServices;
using NativeUI;

namespace SecondLook;

internal static class DraftBridge
{
    static IUIAutomationElement? Source(Anchor source,IntPtr panel){
        bool Here(){
            var fg=NativeBox.GetForegroundWindow();
            return fg==source.Window||fg==panel;
        }
        if(source.Text==null||string.IsNullOrWhiteSpace(source.Page)||!Here())return null;
        var box=NativeBox.Resolve(source.Window,true,true,false,source,out var el);
        return box!=null&&box.Text==source.Text&&Here()?el:null;
    }
    internal static Rect[] Locate(Anchor source,IntPtr panel,string phrase){
        try{
            if(phrase.Length==0||source.Text==null||!source.Text.Contains(phrase,StringComparison.Ordinal)||
               source.Text.IndexOf(phrase,StringComparison.Ordinal)!=source.Text.LastIndexOf(phrase,StringComparison.Ordinal))
                return Array.Empty<Rect>();
            var el=Source(source,panel);
            var doc=(el?.GetCurrentPattern(10014) as IUIAutomationTextPattern)?.DocumentRange;
            var found=doc?.FindText(phrase,0,0);
            if(found!=null&&found.GetText(-1)==phrase&&el!=null){
                var bounds=el.CurrentBoundingRectangle;
                var points=found.GetBoundingRectangles();
                var marks=new System.Collections.Generic.List<Rect>();
                for(int i=0;i+3<points.Length;i+=4){
                    if(points[i+2]<=0||points[i+3]<=0)continue;
                    var r=new Rect(points[i],points[i+1],points[i+2],points[i+3]);
                    if(r.Left>=bounds.left-3&&r.Right<=bounds.right+3&&r.Top>=bounds.top-3&&r.Bottom<=bounds.bottom+3)marks.Add(r);
                }
                return marks.ToArray();
            }
        }catch{}
        return Array.Empty<Rect>();
    }
    internal sealed record Change(Anchor Next,string Before,string After);
    internal static Change? Apply(Anchor source,IntPtr panel,string extra,Change? undo,CancellationToken token){
        try{
            var el=Source(source,panel);
            if(el==null||el.GetCurrentPattern(10002) is not IUIAutomationValuePattern value||value.CurrentIsReadOnly!=0)return null;
            string raw=value.CurrentValue??"";
            if(raw.Contains('\uFFFC')||raw.Contains('\u200b')||raw.Contains('\uFEFF')||
                raw.TrimEnd('\r','\n')!=source.Text||raw.Length>12000)return null;
            if(undo!=null&&raw!=undo.After)return null;
            if(undo==null&&(extra.Length==0||extra.Length>1500||raw.Contains(extra)||extra.Contains('\0')))return null;
            // A rich editor may expose a mention, file chip or inline control.
            // Plain text replacement cannot preserve such objects.
            var a=new CUIAutomationClass();
            var descendants=el.FindAll((TreeScope)4,a.CreateTrueCondition());
            for(int i=0;i<descendants.Length;i++){
                var child=descendants.GetElement(i);
                if(child.CurrentControlType is not (50020 or 50026 or 50025 or 50033))return null;
            }
            string next=undo?.Before??(raw+(raw.Length==0||raw.EndsWith('\n')?"":"\n")+extra);
            // Chromium can briefly expose the previous accessibility snapshot after a DOM edit.
            // Re-resolve the same page, runtime id and full value after a fresh frame.
            if(token.WaitHandle.WaitOne(145)||Source(source,panel)==null)return null;
            var fg=NativeBox.GetForegroundWindow();
            if((fg!=source.Window&&fg!=panel)||value.CurrentValue!=raw||token.IsCancellationRequested)return null;
            value.SetValue(next);
            string expected=next.ReplaceLineEndings("\n");
            for(int i=0;i<6;i++){
                Thread.Sleep(i==0?100:40);
                string actual=value.CurrentValue??"";
                if(actual.ReplaceLineEndings("\n")==expected){
                    var read=NativeBox.Inspect(source.Window,true,true,false,source);
                    if(read?.Text==actual.TrimEnd('\r','\n'))return new Change(read,raw,actual);
                    return null;
                }
                if(actual!=raw)return null;
            }
        }catch{}
        return null;
    }
}

public partial class MainWindow
{
    internal bool Inserting {get;private set;}
    internal event Action<Anchor>? DraftConfirmed;
    DraftBridge.Change? inserted;
    internal bool Confirming=>inserted!=null;
    long expires;
    readonly CancellationTokenSource lifetime=new();
    IntPtr PanelHandle=>new WindowInteropHelper(this).Handle;
    internal async Task CheckReceipt(IntPtr fg){
        if(Inserting||!Confirming||dismissed)return;
        var src=Box;
        if((fg!=src.Window&&fg!=PanelHandle)||Environment.TickCount64>=expires){Close();return;}
        var now=await Task.Run(()=>NativeBox.Inspect(src.Window,true,true,false,src));
        if(dismissed||Inserting||!Confirming)return;
        if(now==null||src.Text!=now.Text){Close();return;}
        Box=now;Nudge.Place(this,now);
    }
    async void TracePhrase(string? addition=null){
        try{
            var src=Box;string word=addition??Phrase.Text;
            if(word==""||!SystemParameters.ClientAreaAnimation||!MayCopy)return;
            var h=PanelHandle;
            var marks=await Task.Run(()=>DraftBridge.Locate(src,h,word));
            if(marks.Length==0||!MayCopy||!IsSame(src)||src.Text!=Box.Text||(!Confirming&&InPerspective))return;
            var to=PointToScreen(new Point(18,Math.Min(ActualHeight*.5,90)));
            new TideTrace(this,src.Window,h,marks,to,addition!=null).Start();
        }catch{}
    }
    async void Append(object sender,RoutedEventArgs e){
        bool deep=sender==AppendNext;
        if(Inserting||Confirming||!MayCopy||copying||copyPending||retired||deep!=InPerspective)return;
        var result=deep?Displayed:null;
        if(deep?(result==null||result.canCompare||perspectiveWork!=null):(!IsSuggestion||(!exploring&&!IsInsight)))return;
        string extra=(deep?result!.draft:Proposed.Text).Trim();
        var status=deep?RethinkStatus:Status;
        if(!Has(extra))return;
        var src=Box;int v=version;
        Inserting=true;Surface.IsEnabled=false;
        status.Text="正在核对原文…";
        try{
            bool match=deep?await result!.StillCurrentAsync(src,lifetime.Token,strict:true):
                VerifySource!=null && await VerifySource();
            if(!match||!MayCopy||v!=version||!IsSame(src)||Box.Text!=src.Text||retired||
                (deep?!ReferenceEquals(Displayed,result):Proposed.Text.Trim()!=extra)){
                status.Text="原文或对话已变，未写入。";return;
            }
            var h=PanelHandle;
            var change=await Task.Run(()=>DraftBridge.Apply(src,h,extra,null,lifetime.Token));
            if(dismissed)return;
            if(change==null){
                (deep?deepTrace:ReviewTrace)?.Mark(Step.操作失败);
                if(!deep)ClipTools.Tag="fallback";
                status.Text="未确认写入，请检查原框或用复制。";return;
            }
            inserted=change;Box=change.Next;
            appendTrace=deep?deepTrace:ReviewTrace;
            appendTrace?.Mark(Step.补入);
            DraftConfirmed?.Invoke(Box);
            expires=Environment.TickCount64+15000;
            Scroll.Visibility=Reading.Visibility=Headline.Visibility=AdviceFooter.Visibility=RethinkFooter.Visibility=
                ToolsFooter.Visibility=HeaderActions.Visibility=RethinkBack.Visibility=ParkButton.Visibility=ChangeMode.Visibility=Visibility.Collapsed;
            Receipt.Visibility=Visibility.Visible;
            Hint.Text="已补入";Horizon.Height=32;Sky.State("ready");
            CloseButton.ToolTip="保留补句并收起";
            UpdateLayout();TideMotion.Reveal(Surface);TracePhrase(extra);
        }catch{status.Text="未确认写入，请检查原框。";}
        finally{Inserting=false;Surface.IsEnabled=true;}
    }
    async void UndoAddition(object sender,RoutedEventArgs e){
        if(Inserting||inserted==null||!MayCopy)return;
        if(Environment.TickCount64>=expires){Close();return;}
        var src=Box;var change=inserted;var h=PanelHandle;
        Inserting=true;UndoAppend.IsEnabled=false;
        try{
            var reverted=await Task.Run(()=>DraftBridge.Apply(src,h,"",change,lifetime.Token));
            if(dismissed)return;
            if(reverted!=null){appendTrace?.Mark(Step.撤回);Box=reverted.Next;DraftConfirmed?.Invoke(Box);}
            else appendTrace?.Mark(Step.撤回未确认);
            ReceiptText.Text=reverted==null?"无法确认撤回，请检查原框。":"已撤回，原文保留";
            Hint.Text="另想";
            await Task.Delay(850);
            if(!dismissed)Close();
        }catch{appendTrace?.Mark(Step.撤回未确认);ReceiptText.Text="无法确认撤回，请检查原框。";}
        finally{Inserting=false;}
    }
}

// A short, non-interactive light pass. Never select text or take focus.
internal sealed class TideTrace:Window
{
    [DllImport("user32.dll")] static extern int GetWindowLong(IntPtr h,int index);
    [DllImport("user32.dll")] static extern int SetWindowLong(IntPtr h,int index,int style);
    readonly IntPtr source,card;
    readonly Rect[] marks;
    readonly Point end;
    readonly bool back;
    readonly DispatcherTimer tick=new(){Interval=TimeSpan.FromMilliseconds(22)};
    long start;
    internal TideTrace(Window owner,IntPtr source,IntPtr card,Rect[] marks,Point end,bool back){
        Owner=owner;this.source=source;this.card=card;this.marks=marks;this.end=end;this.back=back;
        AllowsTransparency=true;WindowStyle=WindowStyle.None;Background=Brushes.Transparent;
        ShowActivated=false;ShowInTaskbar=false;Topmost=true;IsHitTestVisible=false;ResizeMode=ResizeMode.NoResize;
        tick.Tick+=(_,_)=>{
            var active=NativeBox.GetForegroundWindow();
            if(Environment.TickCount64-start>=1050||!Owner.IsVisible||(source!=active&&card!=active))Close();
            else InvalidateVisual();
        };
        Closed+=(_,_)=>tick.Stop();
    }
    internal void Start(){
        var bounds=new Rect(end,end);
        foreach(var m in marks)bounds.Union(m);
        bounds.Inflate(18,58);
        if(bounds.Width>3200||bounds.Height>1900)return;
        double dpi=Math.Max(1,NativeBox.GetDpiForWindow(source)/96d);
        Width=bounds.Width/dpi;Height=bounds.Height/dpi;
        var h=new WindowInteropHelper(this).EnsureHandle();
        SetWindowLong(h,-20,GetWindowLong(h,-20)|0x080000a0);
        NativeBox.SetWindowPos(h,new IntPtr(-1),(int)bounds.X,(int)bounds.Y,0,0,0x11);
        start=Environment.TickCount64;Show();tick.Start();
    }
    protected override void OnRender(DrawingContext d){
        if(!IsVisible)return;
        var t=Math.Clamp((Environment.TickCount64-start)/1050d,0,1);
        var color=back?0x12ac8au:0xe3a238u;
        d.PushOpacity(Math.Min(1,(1-t)*5));
        foreach(var r in marks){
            var box=new Rect(PointFromScreen(r.TopLeft),PointFromScreen(r.BottomRight));
            if(!back||t>.48){
                d.DrawRoundedRectangle(TideScene.Ink(color,48),null,box,4,4);
                d.DrawLine(new Pen(TideScene.Ink(color),1.6),box.BottomLeft,box.BottomRight);
            }
        }
        var a=PointFromScreen(marks[^1].BottomRight);var b=PointFromScreen(end);
        var mid=new Point((a.X+b.X)/2,Math.Min(a.Y,b.Y)-43);
        Point At(double q)=>new Point((1-q)*(1-q)*a.X+2*q*(1-q)*mid.X+q*q*b.X,(1-q)*(1-q)*a.Y+2*q*(1-q)*mid.Y+q*q*b.Y);
        double f=Math.Clamp((t-.08)/.63,0,1);
        for(int i=0;i<24;i++){
            double u=f-i*.013;
            if(u<=0||u>=1)continue;
            d.DrawEllipse(TideScene.Ink(color,(byte)(230-9*i)),null,At(back?1-u:u),3-i*.09,3-i*.09);
        }
        d.Pop();
    }
}
