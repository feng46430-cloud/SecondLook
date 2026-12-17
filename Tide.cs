using System;
using System.Windows;
using System.Windows.Media;
using System.Windows.Media.Animation;
using System.Windows.Threading;
using System.Runtime.CompilerServices;
using System.Runtime.InteropServices;

namespace SecondLook;

public sealed class TideScene : FrameworkElement
{
    readonly DispatcherTimer clock=new(DispatcherPriority.Background);
    public bool Orb {get;set;}
    public bool Round {get;set;}
    public string Phase {get;private set;}="idle";
    public TideScene(){
        IsHitTestVisible=false;ClipToBounds=true;
        clock.Tick+=(_,_)=>{if(!SystemParameters.ClientAreaAnimation)clock.Stop();InvalidateVisual();};
        IsVisibleChanged+=(_,_)=>Refresh();
        Loaded+=(_,_)=>Refresh();
        Unloaded+=(_,_)=>clock.Stop();
    }
    public void State(string phase){
        if(Phase==phase)return;
        Phase=phase;Refresh();
    }
    void Refresh(){
        clock.Interval=TimeSpan.FromMilliseconds(Phase=="idle"?90:40);
        if(IsLoaded && IsVisible && SystemParameters.ClientAreaAnimation)clock.Start();else clock.Stop();
        InvalidateVisual();
    }
    internal static SolidColorBrush Ink(uint c,byte a=255){
        var brush=new SolidColorBrush(Color.FromArgb(a,(byte)(c>>16),(byte)(c>>8),(byte)c));
        brush.Freeze();return brush;
    }
    static readonly Brush[] day={Ink(0x9bd9be,175),Ink(0x5cb9a5),Ink(0x288e87),Ink(0x116265),Ink(0x083e49)};
    static readonly Brush[] evening={Ink(0xe3a889,144),Ink(0x9e8487),Ink(0x506780),Ink(0x2e4d68),Ink(0x192e48)};
    static readonly Brush[] midnight={Ink(0x8ba9c6,144),Ink(0x5986a8),Ink(0x316181),Ink(0x1d425d),Ink(0x132941)};
    static readonly Brush gold=Ink(0xffdfa3),mint=Ink(0x98f3dd);
    protected override void OnRender(DrawingContext d){
        double w=ActualWidth,h=ActualHeight;
        if(w<1||h<1)return;
        double t=SystemParameters.ClientAreaAnimation?Environment.TickCount64/1000d:0;
        bool waiting=Phase is "think" or "compare", lit=Phase!="idle"&&!waiting;
        int hour=DateTime.Now.Hour;
        bool night=hour<6||hour>=20, dusk=hour>=17&&!night;
        var hills=night?midnight:dusk?evening:day;
        var rect=new Rect(0,0,w,h);
        double r=Orb?w/2:18;
        d.PushClip(new RectangleGeometry(new Rect(0,0,w,h+(Round||Orb?0:r)),r,r));
        d.PushClip(new RectangleGeometry(rect));
        uint dark=night?0x101c35u:dusk?0x252d44u:0x053039u;
        var sky=new LinearGradientBrush{EndPoint=new Point(0,1)};
        sky.GradientStops.Add(new GradientStop(Ink(night?0x132944u:dusk?0x594d65u:0x176069u).Color,0));
        sky.GradientStops.Add(new GradientStop(Ink(night?0x396283u:dusk?0xc68475u:0x69afa3u).Color,.49));
        sky.GradientStops.Add(new GradientStop(Ink(night?0x5887a9u:dusk?0xffc18du:0xcee4bbu).Color,.76));
        d.DrawRectangle(sky,null,rect);
        bool low=!Orb && h<105;
        double x=w*(Orb?.53:.865), y=h*(Orb?.385:low?.63:.465)+Math.Sin(t*.48)*Math.Min(1.55,h*.009);
        double radius=Orb?w*.176:Math.Min(23,h*(low?.125:.137));
        var sun=new Point(x,y);
        for(int i=0;i<(Orb?4:night?20:8);i++){
            double size=(i%3+1)*.27;
            d.DrawEllipse(Ink(0xfff9dc,(byte)((night?149:95)+43*Math.Sin(i+t*.48))),null,
                new Point(w*((i*.618+0.07)%1),h*((i*.247+.09)% .61)),size,size);
        }
        var glow=new RadialGradientBrush();
        uint warm=night?0xcceaffu:0xffdb8bu;
        glow.GradientStops.Add(new GradientStop(Ink(warm,235).Color,0));
        glow.GradientStops.Add(new GradientStop(Ink(warm,111).Color,.34));
        glow.GradientStops.Add(new GradientStop(Ink(warm,0).Color,1));
        double reach=radius*((lit?3.95:3.45)+.22*Math.Sin(t*(waiting?2.5:.75)));
        d.DrawEllipse(glow,null,sun,reach,reach);
        for(int i=1;i<=(Orb?1:2);i++){
            double rad=radius*(1+i*.52+.055*Math.Sin(t+i));
            d.DrawEllipse(null,new Pen(Ink(warm,(byte)(85-i*22)),.8),sun,rad,rad);
        }
        var disc=new LinearGradientBrush(Ink(0xfffff3).Color,Ink(night?0xaff0ffu:0xffbb5fu).Color,90);
        disc.GradientStops.Add(new GradientStop(Ink(night?0xe3f9ffu:0xffebafu).Color,.48));
        d.DrawEllipse(disc,null,sun,radius,radius);
        if(!Orb && !low){
            var gull=new Pen(Ink(0xfff7d8,200),1.2);
            for(int i=0;i<3;i++){
                double bx=x-30-9*i+3*Math.Sin(t*.26),by=y-radius*(1.05+.48*Math.Sin(i*2));
                double a=3+i*.64;
                d.DrawLine(gull,new Point(bx-a,by-1.4),new Point(bx,by+.7));
                d.DrawLine(gull,new Point(bx,by+.7),new Point(bx+a,by-1.8));
            }
        }
        for(int i=0;i<hills.Length;i++){
            double speed=waiting?.65:.2;
            double H(double u){
                double curve=.059*Math.Sin(10*u+i*1.4)+.036*Math.Sin(21*u-i*.75)
                    +.027*Math.Cos(u*34+i+Math.Sin(speed*t))+.011*Math.Sin(t*.31+i);
                double baseY=low?.785+i*.046:.576+i*.086;
                return h*(baseY+curve*(low?.62:1));
            }
            var path=new StreamGeometry();
            using(var g=path.Open()){
                g.BeginFigure(new Point(-1,h+2),true,true);
                int n=Orb?24:100;
                for(int j=0;j<=n;j++)g.LineTo(new Point(w*j/n,H((double)j/n)),true,true);
                g.LineTo(new Point(w+1,h+2),true,false);
            }
            path.Freeze();
            d.DrawGeometry(hills[i],new Pen(Ink(0xeaffea,(byte)(i<3?68:34)),.72),path);
        }
        if(!Orb){
            // The scenic layers stay behind a continuous dark reading surface.
            var shade=new LinearGradientBrush{EndPoint=new Point(1,0)};
            shade.GradientStops.Add(new GradientStop(Ink(dark).Color,0));
            shade.GradientStops.Add(new GradientStop(Ink(dark,249).Color,.41));
            shade.GradientStops.Add(new GradientStop(Ink(dark,239).Color,.56));
            shade.GradientStops.Add(new GradientStop(Ink(dark,214).Color,.655));
            shade.GradientStops.Add(new GradientStop(Ink(dark,167).Color,.717));
            shade.GradientStops.Add(new GradientStop(Ink(dark,75).Color,.782));
            shade.GradientStops.Add(new GradientStop(Ink(dark,0).Color,.837));
            d.DrawRectangle(shade,null,rect);
        }
        bool twin=Phase is "compare" or "split" or "join";
        // Anchor animated strokes to the bottom inset. Additional lines of
        // text must not make the waves taller or lift them into the copy.
        for(int branch=0;branch<(twin?2:1);branch++){
            var b=branch==0?gold:mint;
            Point P(double u){
                double span=Phase=="join"?1-u:Phase=="split"?u:1;
                double wave=Math.Sin(8*u-t*(waiting?1.55:.52));
                double level=Orb?h*.84:h-(low?13:15);
                return new Point(w*u,level+(Orb?2.3:4.2)*wave+
                    (twin?(branch==0?1:-1)*span*(Orb?3:6):0));
            }
            var river=new StreamGeometry();
            using(var g=river.Open()){
                g.BeginFigure(P(0),false,false);
                for(int j=1;j<=64;j++)g.LineTo(P(j/64d),true,true);
            }
            river.Freeze();
            d.PushOpacity(waiting||twin?.78:Orb?.66:.45);
            d.DrawGeometry(null,new Pen(b,twin?1.35:.95),river);
            double f=(t*(waiting?.4:.096)+branch*.21)%1;
            d.DrawEllipse(b,null,P(f),Orb?1.1:1.7,Orb?1.1:1.7);d.Pop();
        }
        d.Pop();d.Pop();
    }
}

internal static class TideMotion
{
    public static void Reveal(FrameworkElement surface,double start=.88){
        if(!SystemParameters.ClientAreaAnimation)return;
        if(surface.RenderTransform is not ScaleTransform zoom || zoom.IsFrozen){
            surface.RenderTransformOrigin=new Point(.94,.94);
            surface.RenderTransform=zoom=new ScaleTransform();
        }
        double current=zoom.HasAnimatedProperties?zoom.ScaleX:start;
        var anim=new DoubleAnimation(current,1,TimeSpan.FromMilliseconds(290)){EasingFunction=new CubicEase{EasingMode=EasingMode.EaseOut},FillBehavior=FillBehavior.Stop};
        zoom.BeginAnimation(ScaleTransform.ScaleXProperty,anim);
        zoom.BeginAnimation(ScaleTransform.ScaleYProperty,anim);
    }
    static readonly ConditionalWeakTable<Window,Follow> paths=new();
    public static void Dock(Window w,IntPtr hwnd,int x,int y){
        paths.GetValue(w,_=>new Follow(w,hwnd)).Aim(x,y);
    }
    sealed class Follow
    {
        readonly Window w;readonly IntPtr hwnd;
        readonly DispatcherTimer timer=new(){Interval=TimeSpan.FromMilliseconds(16)};
        double left,top;int tx,ty;
        public Follow(Window w,IntPtr hwnd){
            this.w=w;this.hwnd=hwnd;
            w.IsVisibleChanged+=(_,_)=>{if(!w.IsVisible)timer.Stop();};
            timer.Tick+=(_,_)=>{
                if(!w.IsVisible){timer.Stop();return;}
                if(Math.Abs(tx-left)+Math.Abs(ty-top)<1)Snap();
                else {left+=(tx-left)*.36;top+=(ty-top)*.36;Move();}
            };
        }
        void Move()=>NativeBox.SetWindowPos(hwnd,new IntPtr(-1),(int)Math.Round(left),(int)Math.Round(top),0,0,0x11);
        void Snap(){timer.Stop();left=tx;top=ty;Move();}
        public void Aim(int x,int y){
            tx=x;ty=y;
            double dist=Math.Abs(tx-left)+Math.Abs(ty-top);
            if(!w.IsVisible||!SystemParameters.ClientAreaAnimation||dist>245||dist<1)Snap();
            else if(!timer.IsEnabled)timer.Start();
        }
    }
    [DllImport("user32.dll")] static extern bool GetCursorPos(out System.Drawing.Point p);
    public static bool Near(int x,int y,int width,int height)=>GetCursorPos(out var pt)&&
        pt.X>=x-18&&pt.X<=x+width+18&&pt.Y>=y-26&&pt.Y<=y+height+26;
}
