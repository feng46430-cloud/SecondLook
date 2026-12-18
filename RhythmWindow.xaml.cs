using System;
using System.Windows;
using System.Linq;

namespace SecondLook;

public partial class App
{
    RhythmWindow? rhythmPanel;
    void ShowRhythm(){
        if(rhythmPanel!=null){rhythmPanel.Activate();return;}
        if(live.Rhythm==null)return;
        rhythmPanel=new RhythmWindow(live.Rhythm,automatic && !paused && live.AfterAnswer && live.CodexContext);
        rhythmPanel.Closed+=(_,_)=>rhythmPanel=null;
        rhythmPanel.Show();
    }
}

public partial class RhythmWindow : Window
{
    readonly UsageRhythm meter;
    readonly bool available;
    bool confirming;
    internal RhythmWindow(UsageRhythm source,bool active){
        meter=source;
        available=active;
        InitializeComponent();
        MaxHeight=Math.Max(300,SystemParameters.WorkArea.Height-30);
        RefreshView();
    }
    void RefreshView(string notice=""){
        confirming=false;
        Erase.Content="清除节奏统计";
        Toggle.Content=meter.Enabled?"关闭统计":"开启统计";
        Status.Text=!meter.Enabled?"统计已关闭":available?"已开启 · 仅在本机统计":"已开启 · 当前实时、答后或 Codex 前文开关未启用，或处于暂停状态";
        Stats.Text=meter.Summary;
        Notice.Text=meter.Warning??notice;
        Notice.Visibility=Notice.Text.Length==0?Visibility.Collapsed:Visibility.Visible;
        Forecast();
    }
    void Forecast(){
        int delay=(int)Delay.Value,n=meter.Samples;
        Estimate.Text=n==0?$"假设答后 {delay} 秒提示，等待第一条完整间隔。":
            $"假设答后 {delay} 秒提示，在过去 {n} 次输入中能赶上 {meter.Remaining(delay)} 次。";
        int budget=Enumerable.Range(1,30).LastOrDefault(s=>meter.Remaining(s)*5>=n*4);
        Budget.Text=n<10?"累计 10 次后估算赶上八成输入的等待时间。滑杆只做回放，不改变提示。":
            (budget==0?"要赶上八成输入，历史样本要求快于 1 秒。":
            $"按历史样本，要赶上八成输入，可等到 {budget} 秒。")+" 仅供参考，不改变提示。";
    }
    void Slide(object sender,RoutedPropertyChangedEventArgs<double> e){
        if(Budget!=null)Forecast();
    }
    void ToggleClick(object sender,RoutedEventArgs e){
        try{meter.Enable(!meter.Enabled);RefreshView();}
        catch{RefreshView("无法保存开关，请检查本机文件权限。");}
    }
    void EraseClick(object sender,RoutedEventArgs e){
        if(!confirming){
            confirming=true;
            Erase.Content="确认清除";
            Notice.Text="将清空本机节奏统计和正在计时的这一段，保留开关与其他设置。";
            Notice.Visibility=Visibility.Visible;
            return;
        }
        try{meter.Clear();RefreshView("节奏统计已清空。");}
        catch{RefreshView("未完成清除，请检查本机文件权限。");}
    }
    void DoneClick(object sender,RoutedEventArgs e)=>Close();
}
