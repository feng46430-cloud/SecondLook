using System;
using System.Windows.Media.Animation;
using System.Windows.Threading;
using System.Runtime.InteropServices;
using System.Windows;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using Screen=System.Windows.Forms.Screen;
namespace SecondLook;

public partial class Nudge : Window
{
    [DllImport("user32.dll")] static extern int GetWindowLong(IntPtr h,int index);
    [DllImport("user32.dll")] static extern int SetWindowLong(IntPtr h,int index,int style);
    public event Action? Asked;
    public event Action? RethinkRequested;
    bool hasRecall;
    internal bool HasRecall=>hasRecall;
    long noticeUntil;
    string notice="";
    bool waitingNow;
    internal void Glance(string text){
        if(waitingNow||hasRecall)return;
        notice=text;noticeUntil=Environment.TickCount64+2300;
        Caption.Text=text;
        Morph();
    }
    public void SetRecall(string? caption)
    {
        if(IdeaBanner.Visibility==Visibility.Visible && !hasRecall && string.IsNullOrWhiteSpace(caption))return;
        var old=hasRecall;
        hasRecall=!string.IsNullOrWhiteSpace(caption);
        RethinkNow.Content=hasRecall?caption:optionReady?readLabel:"另想一下";
        RethinkNow.ToolTip=hasRecall?"找回上次的另想，继续查看，不重新请求模型。":normalTip;
        ModeGroup.Background=(System.Windows.Media.Brush)FindResource(hasRecall?"ExploreInk":"Sea");
        designWidth=baseWidth+(hasRecall?Math.Max(0,caption!.Length-4)*14:0);
        if(old!=hasRecall)Morph();
    }
    string normalTip="";
    double baseWidth;
    bool optionReady;
    string readLabel="看想法";
    void AskRethink(object sender,RoutedEventArgs e){
        e.Handled=true;
        if(optionReady && !hasRecall)Asked?.Invoke();
        else RethinkRequested?.Invoke();
    }
    public event Action? Stopped;
    internal event Action? IdeaDismissed;
    double bannerHeight;
    internal void ShowIdea(string text,string? voiceTitle=null){
        IdeaTitle.Text=voiceTitle??"另想  ·  换个角度";
        IdeaBanner.ToolTip=voiceTitle==null?"点击收起，不修改对话":"点击停止本次另想，Codex 继续听写";
        IdeaLine.Visibility=text==""?Visibility.Collapsed:Visibility.Visible;
        designWidth=text==""?246:voiceTitle!=null && text.Length<=18?332:382;
        bannerHeight=voiceTitle==null?132:text==""?60:text.Length<=18?88:112;
        if(IdeaBanner.IsVisible && text==IdeaLine.Text)return;
        IdeaLine.Text=text;
        Pill.Visibility=Visibility.Collapsed;
        IdeaBanner.Visibility=Visibility.Visible;
    }
    void HideIdea(object sender,MouseButtonEventArgs e){
        e.Handled=true;
        IdeaDismissed?.Invoke();
        Hide();
    }
    void StopLiveClick(object sender,RoutedEventArgs e){e.Handled=true;Stopped?.Invoke();}
    readonly double designHeight;
    double designWidth;
    bool expose,hover;
    double aimed;
    readonly DispatcherTimer leave=new(){Interval=TimeSpan.FromMilliseconds(320)};
    public Nudge(){
        InitializeComponent();baseWidth=designWidth=Width;designHeight=Height;
        Pill.MouseEnter+=(_,_)=>{leave.Stop();hover=true;Morph();};
        Pill.MouseLeave+=(_,_)=>leave.Start();
        leave.Tick+=(_,_)=>{leave.Stop();hover=Pill.IsMouseOver;Morph();};
        IsVisibleChanged+=(_,_)=>{
            if(!IsVisible){noticeUntil=0;hover=false;leave.Stop();}
            if(!IsVisible && IdeaBanner.Visibility==Visibility.Visible){
                IdeaLine.Text="";IdeaBanner.Visibility=Visibility.Collapsed;
                Pill.Visibility=Visibility.Visible;
            }
            Morph();
        };
        Morph();
    }
    void Morph(){
        bool open=hover||expose||hasRecall||Environment.TickCount64<noticeUntil;
        double target=open?designWidth-14:56;
        DockContent.Width=designWidth-77;
        DockContent.HorizontalAlignment=HorizontalAlignment.Right;
        if(aimed==target&&IsVisible)return;
        aimed=target;
        var start=Pill.ActualWidth;
        Pill.BeginAnimation(WidthProperty,null);
        Pill.Width=target;
        if(open)DockContent.Visibility=Visibility.Visible;
        if(IsVisible && start>0 && SystemParameters.ClientAreaAnimation && Math.Abs(target-start)>1){
            var anim=new DoubleAnimation(start,target,TimeSpan.FromMilliseconds(260)){
                EasingFunction=new CubicEase{EasingMode=EasingMode.EaseOut},FillBehavior=FillBehavior.Stop};
            anim.Completed+=(_,_)=>{if(aimed==56)DockContent.Visibility=Visibility.Collapsed;};
            Pill.BeginAnimation(WidthProperty,anim);
        }else if(!open)DockContent.Visibility=Visibility.Collapsed;
    }
    public void SetStatus(string value,string? detail,int seconds,bool automatic,bool waiting=false)
    {
        if(IdeaBanner.Visibility==Visibility.Visible){
            IdeaLine.Text="";
            IdeaBanner.Visibility=Visibility.Collapsed;
            Pill.Visibility=Visibility.Visible;
        }
        if(value=="手动建议"){
            value=automatic?"自动已跳过":"按需思考";
            detail??=automatic?"请核对当前会话。":"实时建议已关闭，点击「另想一下」可单独思考。";
        }
        bool option=value is "另一路" or "答后再看";
        readLabel=value switch {"答后再看"=>"看核查","还有缺口"=>"看追问",_=>"看想法"};
        optionReady=(option || value=="还有缺口") && !waiting;
        if(!hasRecall)RethinkNow.Content=optionReady?readLabel:"另想一下";
        bool ready=option || value is "还有缺口" or "有条建议" or "有个追问" or "可补一句" or "核对一下";
        waitingNow=waiting;
        if(ready||waiting||value=="正在输入")noticeUntil=0;
        if(Environment.TickCount64<noticeUntil)value=notice;
        if(waiting && seconds>=20){
            value="仍在等待";
            detail="平台还没有返回结果。可以继续编辑，或点方块停止等待。";
        }
        Pill.Tag=option?"option":ready?"ready":waiting && seconds>=20?"slow":null;
        StopLive.Visibility=waiting?Visibility.Visible:Visibility.Collapsed;
        Arrow.Visibility=ready?Visibility.Visible:Visibility.Collapsed;
        RethinkNow.ToolTip=normalTip=optionReady?"查看已有内容，不重新请求模型。":waiting?"停止实时等待并另想。独立思考与对照最多用两次平台额度，原请求可能已计费。":
            "平时会自动判断。点这里深入想一版，再对照已授权的 AI 回答。沿用实时前文设置，最多使用两次平台额度。";
        Pill.Cursor=waiting?System.Windows.Input.Cursors.Arrow:System.Windows.Input.Cursors.Hand;
        if(Caption.Text!=value){
            Caption.Text=value;
            Pulse.Fill=option?System.Windows.Media.Brushes.SteelBlue:value=="自动已跳过" || value=="暂未建议" ? System.Windows.Media.Brushes.DarkGoldenrod :
                value=="停笔后看" ? System.Windows.Media.Brushes.Coral : System.Windows.Media.Brushes.SeaGreen;
        }
        Elapsed.Visibility=waiting?Visibility.Visible:Visibility.Collapsed;
        Elapsed.Text=seconds+"s";
        baseWidth=designWidth=(double)FindResource(waiting?"DockTimerWidth":"DockStatusWidth");
        expose=waiting||ready;
        Sun.State(waiting?"think":ready?"ready":"idle");
        Morph();
        Pill.ToolTip=(string.IsNullOrWhiteSpace(detail)?"":detail+"\n")+(waiting?"点击方块停止等待":ready?"点击查看已有建议":"移近展开，点击「另想一下」深入思考");
    }
    protected override void OnSourceInitialized(EventArgs e)
    {
        base.OnSourceInitialized(e);
        var h=new WindowInteropHelper(this).Handle;
        SetWindowLong(h,-20,GetWindowLong(h,-20)|0x08000080);
    }
    void Open(object sender,MouseButtonEventArgs e){
        e.Handled=true;
        if(!waitingNow)Asked?.Invoke();
    }
    internal Anchor? DockedTo {get;private set;}
    // An automatic glance can wait in the orb instead of opening over the
    // pointer. Explicit opens are never diverted while the pointer approaches.
    internal static bool CoversReader(Anchor box){
        var area=Screen.FromPoint(new System.Drawing.Point(box.Right-2,box.Y)).WorkingArea;
        double dpi=Math.Max(.75,NativeBox.GetDpiForWindow(box.Window)/96d);
        int width=(int)(504*dpi),height=(int)(215*dpi),right=area.Right-(int)(8*dpi);
        int available=right-box.Right-(int)(12*dpi);
        bool stacked=available<width*.72;
        if(stacked){width=(int)(width*.72);height=(int)(height*.72);}
        else width=Math.Min(available,width);
        int bottom=stacked?box.Y-(int)(12*dpi):box.Bottom;
        return TideMotion.Near(stacked?right-width:box.Right+(int)(12*dpi),bottom-height,width,height);
    }
    public static void Place(Window w, Anchor box)
    {
        // Automation and monitor bounds are physical pixels. WPF handles DPI
        // itself; apply only the amount needed to fit the remaining strip.
        var area=Screen.FromPoint(new System.Drawing.Point(box.Right-2,box.Y)).WorkingArea;
        double dpi=NativeBox.GetDpiForWindow(box.Window)/96d;
        if(dpi<=0)dpi=1;
        int gap=(int)Math.Ceiling((double)w.FindResource("DockGap")*dpi);
        int inset=(int)Math.Ceiling((double)w.FindResource("DockInset")*dpi);
        var panel=w as MainWindow;
        var chip=w as Nudge;
        if(chip!=null){
            if(chip.DockedTo is {} last&&(last.Window!=box.Window||last.Key!=box.Key||last.Page!=box.Page))
                chip.noticeUntil=0;
            chip.DockedTo=box with {Text=null};
        }
        double design=panel?.DesignWidth??chip!.designWidth;
        int right=area.Right-inset, top=area.Top+inset, bottom=area.Bottom-inset;
        int x=Math.Max(area.Left+inset,box.Right+gap);
        int available=right-x;
        double minimum=(double)w.FindResource("DockMinScale");
        bool stacked=available<Math.Ceiling(design*dpi*minimum);
        double factor=stacked ? minimum : Math.Min(1,available/(design*dpi));
        factor=Math.Min(factor,(area.Width-2*inset)/(design*dpi));
        int width=(int)Math.Floor(design*dpi*factor+0.0001);
        factor=width/(design*dpi);
        int above=box.Y-gap-top, below=bottom-box.Bottom-gap;
        bool underneath=stacked && above<Math.Min(260*dpi,below);
        int heightLimit=bottom-top;
        if(stacked){
            x=right-width;
            int room=underneath?below:above;
            if(room>180*dpi)heightLimit=Math.Min(heightLimit,room);
        }
        if(chip!=null&&!stacked)x=Math.Min(right,x+(int)Math.Round(504*dpi))-width;
        var zoom=panel?.DockZoom??chip!.DockZoom;
        if(Math.Abs(zoom.ScaleX-factor)>0.00001)zoom.ScaleX=zoom.ScaleY=factor;
        w.Width=width/dpi;
        if(panel!=null)w.MaxHeight=Math.Min(panel.DesignMaxHeight*factor,heightLimit/dpi);
        else w.Height=(chip!.IdeaBanner.Visibility==Visibility.Visible?chip.bannerHeight:chip.designHeight)*factor;

        var handle=new WindowInteropHelper(w).EnsureHandle();
        // WPF owns the size (including SizeToContent); never feed a rounded
        // native size back into the next scale calculation.
        void Move(){
            int height=(int)Math.Ceiling((w.ActualHeight>0?w.ActualHeight:
                panel!=null?420*factor:w.Height)*dpi);
            int y=stacked?(underneath?box.Bottom+gap:box.Y-gap-height):box.Bottom-height;
            y=Math.Clamp(y,top,Math.Max(top,bottom-height));
            if(!w.IsVisible && stacked && TideMotion.Near(x,y,width,height)){
                int other=underneath?box.Y-gap-height:box.Bottom+gap;
                if(other>=top && other+height<=bottom)underneath=!underneath;
                if(underneath) y=Math.Clamp(box.Bottom+gap,top,Math.Max(top,bottom-height));
                else y=Math.Clamp(box.Y-gap-height,top,Math.Max(top,bottom-height));
            }
            TideMotion.Dock(w,handle,x,y);
        }
        Move();
        if(!w.IsVisible){w.Show();Move();}
    }
}

// Non-activating palette shared by the dock and the expanded window.
internal sealed class ModePicker
{
    static readonly (string id,string name,string tip)[] modes={
        ("auto","另想一下","根据目标选角度"),
        ("oppose","反对我","找出最强反例"),
        ("reframe","跳出去","换条路达到目标"),
        ("drift","跑偏了吗","回看最初的要求"),
        ("blind","共同盲点","查找双方都漏掉的事"),
        ("choose","如果是你","做个选择并解释代价")
    };
    public static string Name(string id)=>Array.Find(modes,x=>x.id==id).name??"另想一下";
    readonly Popup menu=new(){StaysOpen=false,AllowsTransparency=true,Focusable=false,PopupAnimation=PopupAnimation.Fade};
    public bool IsOpen=>menu.IsOpen;
    public void Close()=>menu.IsOpen=false;
    public void Show(FrameworkElement anchor, Action<string> choose,bool replace=false)
    {
        if(IsOpen){Close();return;}
        var content=new StackPanel();
        content.Children.Add(new TextBlock{Text=replace?"换个思路 · 将替换这张卡":"选一种思考方式",Margin=new Thickness(9,5,0,6),
            Foreground=(System.Windows.Media.Brush)anchor.FindResource("Sea"),FontWeight=FontWeights.SemiBold,FontSize=14});
        foreach(var item in modes){
            var line=new StackPanel{Orientation=Orientation.Horizontal};
            line.Children.Add(new TextBlock{Text=item.name,Width=88,FontSize=15,FontWeight=FontWeights.SemiBold});
            line.Children.Add(new TextBlock{Text=item.tip,Width=151,VerticalAlignment=VerticalAlignment.Center,FontSize=14,
                Foreground=(System.Windows.Media.Brush)anchor.FindResource("Sub")});
            var button=new Button{Content=line,Focusable=false,Style=(Style)anchor.FindResource("ModeRow")};
            System.Windows.Automation.AutomationProperties.SetName(button,item.name);
            button.Click+=(_,e)=>{e.Handled=true;Close();choose(item.id);};
            content.Children.Add(button);
        }
        content.Children.Add(new TextBlock{Text="点选即开始，最多用两次平台额度",Margin=new Thickness(9,7,0,4),
            Foreground=(System.Windows.Media.Brush)anchor.FindResource("Sub"),FontSize=13});
        menu.PlacementTarget=anchor;
        menu.Placement=PlacementMode.Bottom;
        menu.HorizontalOffset=anchor.ActualWidth-285;
        menu.Child=new Border{CornerRadius=new CornerRadius(15),BorderThickness=new Thickness(1),Padding=new Thickness(9),
            Background=System.Windows.Media.Brushes.White,BorderBrush=(System.Windows.Media.Brush)anchor.FindResource("Added"),
            Child=content};
        menu.IsOpen=true;
    }
}
