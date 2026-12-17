using System;
using System.Globalization;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Media.Animation;
using static SecondLook.TideScene;
namespace SecondLook;

public sealed record Sketch(string before,string after,string from,string to,string unit,string[] items);

public sealed class SketchView:Border
{
    readonly RadioButton a=new(),b=new();
    readonly Diagram chart=new();
    public SketchView(){
        Visibility=Visibility.Collapsed;
        Margin=new Thickness(0,0,0,12);
        CornerRadius=new CornerRadius(14);
        Background=Ink(0xeaf1ec);Padding=new Thickness(6);
        var stack=new StackPanel();
        var tabs=new UniformGrid{Columns=2};
        foreach(var button in new[]{a,b}){
            button.SetResourceReference(StyleProperty,"PageTab");
            button.Click+=(_,_)=>Go(button==b?1:0);
            tabs.Children.Add(button);
        }
        chart.Pick=q=>Go(q);
        stack.Children.Add(tabs);stack.Children.Add(chart);
        stack.Children.Add(new TextBlock{Text="布局示意   ·   左右拖动看变化",FontSize=13,Foreground=Ink(0x385F5B),HorizontalAlignment=HorizontalAlignment.Center,Margin=new Thickness(0,0,0,3)});
        Child=stack;
        chart.IsVisibleChanged+=(_,_)=>{if(chart.IsVisible&&chart.Model!=null&&chart.First){chart.First=false;Go(1,true);}};
    }
    void Go(int end,bool intro=false){
        a.IsChecked=end==0;b.IsChecked=end==1;
        chart.Animate(end,intro);
    }
    public void Set(Sketch? model){
        if(chart.IsMouseCaptured)chart.ReleaseMouseCapture();
        chart.Model=model;
        chart.First=true;
        chart.Reset(0);a.IsChecked=true;
        if(model==null){Visibility=Visibility.Collapsed;return;}
        a.Content=model.before;b.Content=model.after;
        AutomationProperties.SetName(chart,model.before+" 到 "+model.after+" 的布局示意");
        Visibility=Visibility.Visible;
        if(chart.IsVisible&&chart.First){chart.First=false;Go(1,true);}
    }
    sealed class Diagram:FrameworkElement
    {
        internal Sketch? Model;
        internal Action<int>? Pick;
        internal bool First;
        public Diagram(){Height=119;Cursor=Cursors.SizeWE;}
        static readonly DependencyProperty Progress=DependencyProperty.Register("Progress",typeof(double),typeof(Diagram),
            new FrameworkPropertyMetadata(0d,FrameworkPropertyMetadataOptions.AffectsRender));
        double Value=>(double)GetValue(Progress);
        internal void Reset(double v){BeginAnimation(Progress,null);SetValue(Progress,v);}
        internal void Animate(int to,bool intro){
            double old=Value;
            Reset(to);
            if(!SystemParameters.ClientAreaAnimation)return;
            var move=new DoubleAnimationUsingKeyFrames{FillBehavior=FillBehavior.Stop};
            int pause=intro?300:0;
            int duration=intro?860:(int)(160+260*Math.Abs(to-old));
            move.KeyFrames.Add(new DiscreteDoubleKeyFrame(old,KeyTime.FromTimeSpan(TimeSpan.Zero)));
            move.KeyFrames.Add(new DiscreteDoubleKeyFrame(old,KeyTime.FromTimeSpan(TimeSpan.FromMilliseconds(pause))));
            move.KeyFrames.Add(new EasingDoubleKeyFrame(to,KeyTime.FromTimeSpan(TimeSpan.FromMilliseconds(pause+duration)),
                new CubicEase{EasingMode=intro?EasingMode.EaseInOut:EasingMode.EaseOut}));
            BeginAnimation(Progress,move);
        }
        void Seek(double x)=>Reset(Math.Clamp((x-18)/Math.Max(1,ActualWidth-36),0,1));
        void Drag(MouseEventArgs e)=>Seek(e.GetPosition(this).X);
        protected override void OnMouseLeftButtonDown(MouseButtonEventArgs e){if(CaptureMouse()){Drag(e);e.Handled=true;}}
        protected override void OnMouseMove(MouseEventArgs e){if(IsMouseCaptured)Drag(e);}
        protected override void OnMouseLeftButtonUp(MouseButtonEventArgs e){
            if(!IsMouseCaptured)return;
            Drag(e);ReleaseMouseCapture();e.Handled=true;
        }
        protected override void OnLostMouseCapture(MouseEventArgs e){Pick?.Invoke(Value>=.5?1:0);base.OnLostMouseCapture(e);}
        static readonly uint[] colors={0x116962,0xbc5944,0x3a5573,0x80654a,0x505679,0x327978};
        static readonly Typeface face=new("Noto Sans SC, Microsoft YaHei UI, Microsoft YaHei");
        protected override void OnRender(DrawingContext d){
            if(Model is not {} m||ActualWidth<=0)return;
            double w=ActualWidth,p=Value;
            bool book=m.unit=="book",named=m.items.Length>=2;
            int n=named?m.items.Length:book?12:6;
            d.DrawRectangle(Brushes.Transparent,null,new Rect(0,0,w,Height));
            Point Pos(string layout,int i){
                int cols=(n+1)/2;
                if(layout=="focus"){
                    if(i==0)return new Point(.17*w,59);
                    int col=(n-1+2)/3;
                    return new Point(w*(.33+.65*((i-1)%col+.5)/col),25+34*((i-1)/col));
                }
                if(layout=="grid")return new Point(w*((i%cols+.5)/cols),i<cols?32:86);
                if(layout=="parallel")return new Point(w*((i/2+.5)/cols),i%2==0?32:86);
                return new Point(w*(i+.5)/n,56);
            }
            double Size(string layout,int i)=>layout=="focus"?i==0?1.4:.64:layout=="sequence"&&n>7?.73:1;
            void Lines(string layout,double opacity){
                if(opacity<=.001)return;
                d.PushOpacity(opacity);
                var pen=new Pen(Ink(0x8eafa1),1.5);
                if(layout=="sequence")d.DrawLine(pen,new Point(10,56),new Point(w-10,56));
                if(layout=="parallel")foreach(int y in new[]{32,86})d.DrawLine(pen,new Point(10,y),new Point(w-10,y));
                d.Pop();
            }
            Lines(m.from,1-p);Lines(m.to,p);
            for(int i=0;i<n;i++){
                double f=Math.Clamp(p*1.24-.24*i/(n-1),0,1);
                var start=Pos(m.from,i);var end=Pos(m.to,i);
                var pos=start+(end-start)*f;
                double s=Size(m.from,i)*(1-f)+Size(m.to,i)*f;
                double width=book?32:Math.Min(58,(w-24)/n-3),height=book?44:31;
                double x=-width/2,y=-height/2;
                d.PushTransform(new TranslateTransform(pos.X,pos.Y-8*Math.Sin(f*Math.PI)));
                d.PushTransform(new ScaleTransform(s,s));
                d.PushTransform(new RotateTransform(7*Math.Sin(f*Math.PI)*(i%2==0?1:-1)));
                d.DrawRoundedRectangle(Ink(0x0e4241,35),null,new Rect(x+1,y+3,width,height),4,4);
                d.DrawRoundedRectangle(Ink(colors[i%6]),null,new Rect(x,y,width,height),4,4);
                if(book){
                    d.DrawRectangle(Ink(0xffefa6,80),null,new Rect(x+3,y,1.5,height));
                    d.DrawRectangle(Ink(0xfff1b8,190),null,new Rect(x+8,y+6,width-14,1.3));
                    d.DrawEllipse(Ink(0xffffff,52),null,new Point(7,10),7,7);
                }
                var label=new FormattedText(named?m.items[i]:(i+1).ToString("00"),CultureInfo.CurrentCulture,
                    FlowDirection.LeftToRight,face,13,Brushes.Ivory,VisualTreeHelper.GetDpi(this).PixelsPerDip){
                    MaxTextWidth=Math.Max(8,width-4),MaxLineCount=1,Trimming=TextTrimming.CharacterEllipsis,TextAlignment=TextAlignment.Center};
                d.DrawText(label,new Point(x+2,-label.Height/2));
                d.Pop();d.Pop();d.Pop();
            }
        }
    }
}
